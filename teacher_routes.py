import exam_policy as _ep
import base64
import json
import re
from lecture_audience import clock_minutes, clock_label, clock_input, clock_display, clock_start, clock_sort, clock_excel
from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Form, Body, BackgroundTasks, Request, Response
from sqlalchemy.orm import Session, defer
from sqlalchemy import func, extract
from datetime import datetime, date, timedelta
from typing import List, Optional

from database import get_db
from lecture_audience import LectureAudience, timetable_test_slot as _tt_is_test_entry
from security import get_teacher, get_current_user
import grading
import re as _hi_re


def _fix_hi_ordinals(s):
    """Join a number to a following Hindi ordinal suffix so options like
    '12th century' -> '12वीं शताब्दी' don't split ('12 वीं शताब्दी') on render."""
    if not s or not isinstance(s, str):
        return s
    return _hi_re.sub(r'(\d)[ \t\u00A0]+(?=(?:वीं|वाँ|वां|वें|वीँ))', r'\1', s)


def _fix_tr(tr):
    """Normalise a translation result dict in place (question / answer / options)."""
    if not isinstance(tr, dict):
        return tr
    if tr.get("question"):
        tr["question"] = _fix_hi_ordinals(tr["question"])
    if tr.get("answer"):
        tr["answer"] = _fix_hi_ordinals(tr["answer"])
    if isinstance(tr.get("options"), list):
        tr["options"] = [_fix_hi_ordinals(o) for o in tr["options"]]
    return tr

from models import (
    User, TeacherProfile, ClassEntry, ClassStatus,
    RescheduleRequest, RescheduleStatus, DPP, Test, Doubt,
    DoubtStatus, Timetable, Notification, TestStatus,
    Exam, ExamQuestion, ExamAttempt, ExamResult,
    Material, Lecture, TeacherAttendance, ist_iso, ist_now, ist_today
)

def _r2img(v):
    """Exam figure base64 -> R2 URL (naye uploads auto R2 par). Pehle se URL/khaali ho
    to waise ka waisa. R2 na ho to base64 fallback (kabhi na toote)."""
    try:
        return __import__("r2_storage").normalize(v, "exam-q", "image/jpeg") if v else v
    except Exception:
        return v
from security import get_admin
from schemas import (

    ClassEntryCreate, ClassEntryUpdate, ClassEntryOut,
    TimetableCreate, TimetableOut,
    RescheduleCreate, RescheduleOut,
    DPPCreate, DPPOut,
    TestCreate, TestPaperUpload, TestOut,
    DoubtResolve, DoubtOut,
    TeacherDashboard
)

def _hsafe(_n):
    _n=(_n or "file")
    for a,b in (("\u2019","'"),("\u2018","'"),("\u201c",'"'),("\u201d",'"'),("\u2013","-"),("\u2014","-")):
        _n=_n.replace(a,b)
    return _n.encode("latin-1","ignore").decode("latin-1") or "file"


import batch_catalog as _catalog43

router = APIRouter(prefix="/api/teacher", tags=["Teacher"])


@router.get("/app-flags")
def teacher_app_flags(db: Session = Depends(get_db), current_user=Depends(get_current_user)):
    """Portal-wide flags jo frontend ko load par chahiye. require_batch: teacher ko
    test/DPP/material upload me kam-se-kam 1 batch chunna zaroori (admin toggle)."""
    from models import AppSetting
    row = db.query(AppSetting).filter(AppSetting.key == "require_batch").first()
    require_batch = True if (row is None or row.value is None) else (str(row.value).strip() == "1")
    return {"require_batch": require_batch}


@router.get("/tt-batches")
def teacher_tt_batches(db: Session = Depends(get_db), current_user=Depends(get_teacher), compact: bool = False,
                       cards: bool = False, scheduled: bool = False):
    """Active batches for the teacher's timetable builder — 'Completed' batches are hidden
    (admin marks a session Completed to retire it from the dropdowns)."""
    from models import Batch
    query = db.query(Batch).filter(Batch.active == True)
    if compact or cards:
        query = query.options(defer(Batch.banner_b64))
    if cards:
        query = query.add_columns(func.length(Batch.banner_b64))
    rows = query.order_by(Batch.sort.asc(), Batch.id.asc()).all()
    if cards:
        banners = {row.id: bool(size) for row, size in rows}
        rows = [row for row, size in rows]
    rows = [b for b in rows if (getattr(b, "status", "") or "").strip().lower() != "completed"]
    # The full directory also serves tests, material and student lists. Limit only
    # the timetable picker. Never infer a teaching assignment from a course name.
    if scheduled:
        tp = _schedule_profile(current_user, db)
        ids = _scheduled_ids(db, tp, rows)
        rows = [b for b in rows if b.id in ids]
    extra = _catalog43.metadata(rows)
    return {"batches": [{**extra[b.id], "id": b.id, "name": b.name, "session": getattr(b, "session", "") or "",
                         "mode": extra[b.id]["effective_mode"],
                         "type": getattr(b, "type", "") or "",
                         "class_level": b.class_level or "",
                         "can_share": not b.archived_at and (b.status or "").strip().lower() not in ("archived","inactive","draft"),
                         "is_new": bool(getattr(b, "is_new", False)),
                         "standalone": (None if getattr(b, "standalone", None) is None else bool(b.standalone)),
                         "report_mode": ((getattr(b, "report_mode", None) or "").strip().lower() or "regular"),
                         **({"has_banner": banners[b.id]} if cards else {}),
                         "banner": "" if compact or cards else (b.banner_b64 or "")} for b in rows]}


@router.get("/tt-batch-banners")
def teacher_batch_banners(ids: str, db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    """Visible cards only. Keep the same active-batch scope as the directory."""
    from models import Batch
    keys = {int(part) for part in ids.split(",") if re.fullmatch(r"[0-9]{1,10}", part)}
    if not 1 <= len(keys) <= 6:
        raise HTTPException(400, "Select up to six batches")
    rows = db.query(Batch.id, Batch.status, Batch.banner_b64).filter(
        Batch.active == True, Batch.id.in_(keys)).all()
    return {"banners": {str(bid): banner for bid, status, banner in rows
                        if banner and (status or "").strip().lower() != "completed"}}


@router.get("/tt-chapters")
def teacher_tt_chapters(subject: str = "", class_level: str = "", crash: int = 0,
                        db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    """Chapter suggestions (distinct, split on ' + '). crash=1 -> saaf list (tests hatao,
    duplicate chapters merge) — crash course chapter picker + progress ke liye."""
    from models import TimetableEntry
    subject = (subject or "").strip()
    out, seen = [], set()
    def _add(p):
        p = (p or "").strip()
        if p and p.lower() not in seen:
            seen.add(p.lower()); out.append(p)
    syll = []
    if subject:
        try:
            from video_tasks import _chapters_for
            titles, _src = _chapters_for(db, 0, subject, (class_level or ""), ("pe" if crash else ""), "")
            for t in (titles or []):
                syll.append(t if isinstance(t, str) else (t.get("title") if isinstance(t, dict) else str(t)))
        except Exception:
            pass
    if crash:
        try:
            from video_tasks import crash_clean_chapters
            return {"chapters": crash_clean_chapters(syll)[:500]}
        except Exception:
            return {"chapters": [x for x in syll if x][:500]}
    for t in syll:
        _add(t)
    if subject:
        try:
            for r in (db.query(TimetableEntry.chapter)
                      .filter(TimetableEntry.subject == subject,
                              TimetableEntry.chapter != None, TimetableEntry.chapter != "")
                      .distinct().all()):
                for part in (r[0] or "").split(" + "):
                    _add(part)
        except Exception:
            pass
    return {"chapters": out[:500]}


def _tt_batch_id(value):
    """0 means the global timetable only. Invalid IDs must never fall back to global."""
    key = str(value).strip() if value is not None else ""
    if not re.fullmatch(r"0|[1-9][0-9]{0,9}", key):
        raise HTTPException(400, "Choose a batch or the global timetable.")
    return int(key) or None


def _tt_new_batches(payload):
    # Manual creation can explicitly target several batches. Each gets its own rows.
    selected = payload.get("batch_ids") or [payload.get("batch_id") or 0]
    if not isinstance(selected, list):
        raise HTTPException(400, "Choose a valid batch.")
    return list(dict.fromkeys(_tt_batch_id(v) for v in selected))


@router.post("/tt-create")
def teacher_tt_create(payload: dict = Body(...), db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    """Teacher builds a timetable -> saved as PENDING (hidden from students until admin approves)."""
    from models import TimetableEntry
    from datetime import datetime as _dt
    try:
        from admin_routes import _ensure_tt_youtube_column
        _ensure_tt_youtube_column(db)
    except Exception:
        pass
    tp = get_teacher_profile(current_user, db)
    class_name = (payload.get("class_name") or "Class 12").strip()
    subject = (payload.get("subject") or "").strip()
    if not subject:
        raise HTTPException(status_code=400, detail="Subject is required")
    entries = payload.get("entries") or []
    _clean = []
    for e in entries:
        edate = None
        try:
            edate = _dt.strptime((e.get("date") or "").strip(), "%Y-%m-%d").date()
        except Exception:
            pass
        chapters = e.get("chapters")
        if isinstance(chapters, str):
            chapters = [chapters]
        chapters = [c.strip() for c in (chapters or []) if c and c.strip()]
        chapter = " + ".join(chapters) if chapters else (e.get("chapter") or "").strip()
        if not chapter and not edate and not (e.get("time") or "").strip():
            continue
        _clean.append(dict(chapter=chapter, part=(e.get("part") or "").strip(), entry_date=edate,
                           day=(e.get("day") or None), time_text=clock_input(e.get("time"), True, True) or None,
                           entry_type=(e.get("type") or "lecture"),
                           youtube_link=((e.get("youtube") or "").strip() or None)))
    _targets = (_et14_create_batches(db, tp, "add", payload, [c["entry_date"] for c in _clean])
                if "batch_selection" in payload else _tt_new_batches(payload))
    _guard_live_targets(db, tp, _targets)
    added = 0
    for _bid in _targets:
        for c in _clean:
            db.add(TimetableEntry(teacher_id=tp.id, subject=subject, class_name=class_name,
                                  batch_id=_bid, status="pending", **c))
            added += 1
    db.commit()
    return {"ok": True, "added": added, "pending": True}


@router.get("/tt-pending")
def teacher_tt_pending(db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    """The teacher's own PENDING timetable groups (awaiting admin approval)."""
    from models import TimetableEntry, Batch
    tp = get_teacher_profile(current_user, db)
    rows = (db.query(TimetableEntry)
            .filter(TimetableEntry.teacher_id == tp.id, TimetableEntry.status == "pending",
                    TimetableEntry.archive_gen_id.is_(None)).all())
    bmap = {b.id: b.name for b in db.query(Batch.id, Batch.name).all()} if rows else {}
    groups = {}
    for r in rows:
        key = (r.subject or "", r.class_name or "", r.batch_id or 0)
        g = groups.setdefault(key, {"subject": r.subject, "class_name": r.class_name,
                                    "batch_id": r.batch_id, "batch": bmap.get(r.batch_id, "Global"),
                                    "count": 0})
        g["count"] += 1
    return {"groups": list(groups.values())}


@router.delete("/tt-pending")
def teacher_tt_pending_delete(subject: str = "", class_name: str = "", batch_id: Optional[int] = None,
                              db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    """Teacher deletes their own still-pending group (before approval)."""
    from models import TimetableEntry
    tp = get_teacher_profile(current_user, db)
    q = db.query(TimetableEntry).filter(TimetableEntry.teacher_id == tp.id,
                                        TimetableEntry.status == "pending",
                                        TimetableEntry.archive_gen_id.is_(None),
                                        TimetableEntry.subject == subject,
                                        TimetableEntry.class_name == class_name)
    q = q.filter(TimetableEntry.batch_id == _tt_batch_id(batch_id))
    n = q.delete(synchronize_session=False)
    db.commit()
    return {"ok": True, "deleted": n}


def _ensure_urgent_enabled_column():
    """Runs at import so teacher_profiles.urgent_enabled ALWAYS exists before any query."""
    try:
        from database import engine
        from sqlalchemy import text as _t
        with engine.connect() as conn:
            conn.execute(_t("ALTER TABLE teacher_profiles ADD COLUMN urgent_enabled BOOLEAN DEFAULT 1"))
            conn.commit()
    except Exception:
        pass


_ensure_urgent_enabled_column()


# ---- per-teacher "can see students" access control (app_settings, no migration) ----
STUDENTS_ACCESS_KEY = "teacher_students_ids"


def _students_allowed_ids(db):
    """Set of teacher PROFILE ids jinhe 'My Students' + phone dikhana allowed hai."""
    try:
        from models import AppSetting
        row = db.query(AppSetting).filter(AppSetting.key == STUDENTS_ACCESS_KEY).first()
        if not row or not row.value:
            return set()
        return {int(x) for x in str(row.value).replace(",", " ").split() if x.strip().isdigit()}
    except Exception:
        return set()


def _teacher_sees_students(tp, db):
    """True agar is teacher ko students ki full details (My Students + phone) dikhana allowed hai.
    Default: OFF (admin panel se per-teacher enable hota hai)."""
    try:
        return bool(tp) and tp.id in _students_allowed_ids(db)
    except Exception:
        return False


def get_teacher_profile(user, db, *, with_photo=False):
    # Most teacher actions only need role, assignment or policy metadata.
    # Fetching the portrait for every tab can repeatedly transfer a base64 image.
    query = db.query(TeacherProfile)
    if not with_photo:
        query = query.options(defer(TeacherProfile.photo_b64))
    profile = query.filter(TeacherProfile.user_id == user.id).first()
    if not profile:
        raise HTTPException(status_code=404, detail="Teacher profile not found")
    return profile

def notify(db, user_id: int, title: str, message: str, notif_type: str,
           sender_id=None, sender_role=None, batch_key=None, batch_label=None, ref=None):
    """Helper to create notification (v93: sender/batch fields optional — views tracking)"""
    n = Notification(user_id=user_id, title=title, message=message, notif_type=notif_type,
                     sender_id=sender_id, sender_role=sender_role,
                     batch_key=batch_key, batch_label=batch_label)
    n._mvs_pushed = True   # neeche khud push -> models auto-push listener skip kare (double na ho)
    db.add(n)
    # phone push (best-effort, non-blocking; queue coalesces bulk sends)
    try:
        import push_service, re as _re
        _t = _re.sub(r"^[\s\W_]*(?=[A-Za-z0-9ऀ-ॿ])", "", str(title or "")).strip() or "MVS Foundation"
        _pp = push_service.portal_for_user(db, user_id)   # recipient ka portal -> SAHI app khule
        # DEEP-LINK: tap karte hi SAHI section (+item) khule (student root '/' -> helper sambhaalta hai).
        push_service.enqueue([user_id], _t, message, url=push_service.deeplink_url(_pp, notif_type, ref), portal=_pp)
    except Exception:
        pass

def _schedule_profile(user, db):
    # Read only the fields used by teaching schedules. The profile can contain a large photo.
    from sqlalchemy.orm import load_only
    tp = db.query(TeacherProfile).options(load_only(
        TeacherProfile.id, TeacherProfile.subjects, TeacherProfile.subject_classes,
        TeacherProfile.reschedule_count_this_month, TeacherProfile.reschedule_reset_month
    )).filter(TeacherProfile.user_id == user.id).first()
    if not tp:
        raise HTTPException(404, "Teacher profile not found")
    return tp


# ===== DASHBOARD =====
@router.get("/dashboard", response_model=TeacherDashboard)
def teacher_dashboard(db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    from sqlalchemy import case
    from models import DppPack
    tp = _schedule_profile(current_user, db)
    now = ist_now()
    month_start = date(now.year, now.month, 1)
    week_start = now.date() - timedelta(days=now.weekday())
    teacher_id = tp.id
    rescheduled = tp.reschedule_count_this_month
    if tp.reschedule_reset_month != now.month:
        rescheduled = tp.reschedule_count_this_month = 0
        tp.reschedule_reset_month = now.month
        db.commit()

    def count_if(condition):
        return func.count(case((condition, 1)))

    total_done, monthly_done, weekly_done = db.query(
        func.count(Lecture.id), count_if(Lecture.lecture_date >= month_start),
        count_if(Lecture.lecture_date >= week_start)
    ).filter(Lecture.teacher_id == teacher_id).one()
    pending = ClassEntry.status == ClassStatus.pending
    total_pending, total_rescheduled, monthly_pending = db.query(
        count_if(pending), count_if(ClassEntry.status == ClassStatus.rescheduled),
        count_if(pending & (ClassEntry.scheduled_date >= month_start))
    ).filter(ClassEntry.teacher_id == teacher_id).one()

    # Separate scalar counts avoid multiplying counts through a join.
    total_dpps, total_tests, unresolved = db.query(
        db.query(func.count(DppPack.id)).filter(DppPack.teacher_id == teacher_id).scalar_subquery(),
        db.query(func.count(Exam.id)).filter(Exam.teacher_id == teacher_id, Exam.is_active == True).scalar_subquery(),
        db.query(func.count(Doubt.id)).filter(
            Doubt.teacher_id == teacher_id, Doubt.assigned_to_admin.isnot(True),
            Doubt.status == DoubtStatus.pending).scalar_subquery()
    ).one()

    return TeacherDashboard(
        total_done=total_done, total_pending=total_pending,
        total_rescheduled=total_rescheduled, monthly_done=monthly_done,
        monthly_pending=monthly_pending, weekly_done=weekly_done,
        reschedule_this_month=rescheduled,
        total_dpps=total_dpps, total_tests=total_tests,
        unresolved_doubts=unresolved
    )

# ===== TIMETABLE =====
@router.post("/timetable", response_model=TimetableOut)
def add_timetable(req: TimetableCreate, db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    tp = get_teacher_profile(current_user, db)
    entry = Timetable(teacher_id=tp.id, **req.model_dump())
    db.add(entry)
    db.commit()
    db.refresh(entry)
    return entry

@router.get("/timetable", response_model=List[TimetableOut])
def get_timetable(db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    tp = get_teacher_profile(current_user, db)
    return db.query(Timetable).filter(Timetable.teacher_id == tp.id, Timetable.is_active == True).all()

# ===== CLASSES =====
@router.post("/classes", response_model=ClassEntryOut)
def create_class(req: ClassEntryCreate, db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    tp = get_teacher_profile(current_user, db)
    entry = ClassEntry(teacher_id=tp.id, **req.model_dump())
    db.add(entry)
    db.commit()
    db.refresh(entry)
    return entry

@router.get("/classes", response_model=List[ClassEntryOut])
def get_classes(
    status: Optional[str] = None,
    subject: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user=Depends(get_teacher)
):
    tp = get_teacher_profile(current_user, db)
    q = db.query(ClassEntry).filter(ClassEntry.teacher_id == tp.id)
    if status:
        q = q.filter(ClassEntry.status == status)
    if subject:
        q = q.filter(ClassEntry.subject == subject)
    return q.order_by(ClassEntry.scheduled_date, ClassEntry.scheduled_time).all()

@router.get("/classes/today", response_model=List[ClassEntryOut])
def get_today_classes(db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    tp = get_teacher_profile(current_user, db)
    return db.query(ClassEntry).filter(
        ClassEntry.teacher_id == tp.id,
        ClassEntry.scheduled_date == ist_today()
    ).order_by(ClassEntry.scheduled_time).all()

@router.patch("/classes/{class_id}/upload", response_model=ClassEntryOut)
def upload_class_pdf(
    class_id: int,
    drive_link: str,
    db: Session = Depends(get_db),
    current_user=Depends(get_teacher)
):
    """Teacher uploads PDF → status auto-Done"""
    tp = get_teacher_profile(current_user, db)
    entry = db.query(ClassEntry).filter(
        ClassEntry.id == class_id,
        ClassEntry.teacher_id == tp.id
    ).first()
    if not entry:
        raise HTTPException(status_code=404, detail="Class not found")
    entry.drive_link = drive_link
    entry.status = ClassStatus.done
    db.commit()
    db.refresh(entry)
    return entry

# ===== RESCHEDULE =====
@router.post("/reschedule", response_model=RescheduleOut)
def request_reschedule(req: RescheduleCreate, db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    tp = get_teacher_profile(current_user, db)
    now = ist_now()

    # Reset if new month
    if tp.reschedule_reset_month != now.month:
        tp.reschedule_count_this_month = 0
        tp.reschedule_reset_month = now.month

    # NOTE: Monthly reschedule limit hata di gayi hai. Teacher jitni baar chahe
    # reschedule request bhej sakta hai — har request admin approval par hi
    # apply hoti hai. Count sirf tracking/reporting ke liye rakha gaya hai.

    class_entry = db.query(ClassEntry).filter(
        ClassEntry.id == req.class_entry_id,
        ClassEntry.teacher_id == tp.id
    ).first()
    if not class_entry:
        raise HTTPException(status_code=404, detail="Class not found")

    # Check existing pending request
    existing = db.query(RescheduleRequest).filter(
        RescheduleRequest.class_entry_id == req.class_entry_id,
        RescheduleRequest.status == RescheduleStatus.pending
    ).first()
    if existing:
        raise HTTPException(status_code=400, detail="A request for this class is already pending")

    # Mark class as rescheduled (pending admin approval)
    class_entry.status = ClassStatus.rescheduled

    rs = RescheduleRequest(
        class_entry_id=req.class_entry_id,
        teacher_id=tp.id,
        original_date=class_entry.scheduled_date,
        original_time=class_entry.scheduled_time,
        new_date=req.new_date,
        new_time=req.new_time,
        reason=req.reason,
        status=RescheduleStatus.pending
    )
    db.add(rs)

    # Notify all admins
    admins = db.query(User).filter(User.role == "admin").all()
    for admin in admins:
        notify(db, admin.id,
               f"Reschedule Request — {current_user.name}",
               f"{class_entry.subject} ({class_entry.class_name}) ko {req.new_date} pe reschedule karna chahte hain. Reason: {req.reason}",
               "reschedule_request")

    db.commit()
    db.refresh(rs)
    _log_activity(db, tp, "reschedule_request", class_entry.subject or "", "",
                  "Reschedule to %s%s \u2014 %s" % (req.new_date, (" " + (req.new_time or "")) if req.new_time else "", (req.reason or "")[:200]))
    return rs

# Timetable requests use tt_entry_id instead of class_entry_id. Legacy
# class requests keep their response fields and ISO time values.
from datetime import time as _ScheduleTime


class ScheduleHistoryOut(RescheduleOut):
    class_entry_id: Optional[int] = None
    tt_entry_id: Optional[int] = None
    original_date: Optional[date] = None
    original_time: Optional[_ScheduleTime] = None
    batch_id: Optional[int] = None
    batch_name: Optional[str] = None
    batch_session: Optional[str] = None


@router.get("/reschedule", response_model=List[ScheduleHistoryOut])
def get_my_reschedules(db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    from models import TimetableEntry as T, Batch as B
    tp = _schedule_profile(current_user, db)
    q = (db.query(RescheduleRequest, T.batch_id, B.name, B.session)
         .outerjoin(T, T.id == RescheduleRequest.tt_entry_id)
         .outerjoin(B, B.id == T.batch_id)
         .filter(RescheduleRequest.teacher_id == tp.id)
         .order_by(RescheduleRequest.created_at.desc(), RescheduleRequest.id.desc()))
    result = []
    for row, bid, batch, session in q:
        item = ScheduleHistoryOut.model_validate(row, from_attributes=True)
        item.batch_id, item.batch_name, item.batch_session = bid, batch, session
        result.append(item)
    return result

# ===== DPP =====
@router.post("/dpp", response_model=DPPOut)
def upload_dpp(req: DPPCreate, db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    tp = get_teacher_profile(current_user, db)
    dpp = DPP(teacher_id=tp.id, **req.model_dump())
    db.add(dpp)
    db.commit()
    db.refresh(dpp)
    # Notify students of this subject — har change ka update students tak pahunchna chahiye
    try:
        from models import StudentProfile
        for sp in db.query(StudentProfile).options(defer(StudentProfile.photo_b64)).all():
            if sp.subjects and (dpp.subject or "").strip() in sp.subjects and sp.user:
                notify(db, sp.user_id,
                       f"\U0001F4DD New DPP: {(dpp.subject or '').strip()}",
                       f"{_name_honorific(current_user.name, tp.gender)} has posted a new {(dpp.subject or '').strip()} DPP ({dpp.reference or 'General'}). Tap to open the DPP section.",
                       "new_dpp")
        db.commit()
    except Exception:
        db.rollback()
    return dpp

@router.get("/dpp", response_model=List[DPPOut])
def get_dpps(db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    tp = get_teacher_profile(current_user, db)
    return db.query(DPP).filter(DPP.teacher_id == tp.id).all()

# ===== TESTS =====
@router.post("/tests", response_model=TestOut)
def create_test(req: TestCreate, db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    tp = get_teacher_profile(current_user, db)
    test = Test(teacher_id=tp.id, **req.model_dump())
    db.add(test)
    db.commit()
    db.refresh(test)
    # Notify students of this subject about the new test
    try:
        from models import StudentProfile
        when = f"{test.test_date} {test.test_time or ''}".strip()
        for sp in db.query(StudentProfile).options(defer(StudentProfile.photo_b64)).all():
            if sp.subjects and (test.subject or "").strip() in sp.subjects and sp.user:
                notify(db, sp.user_id,
                       f"\U0001F9EA New Test Scheduled: {(test.subject or '').strip()}",
                       f"{_name_honorific(current_user.name, tp.gender)} has scheduled a new {(test.subject or '').strip()} test — {when}. Tap to open the Tests section.",
                       "test_reminder")
        db.commit()
    except Exception:
        db.rollback()
    return test

@router.patch("/tests/{test_id}/upload-paper")
def upload_question_paper(
    test_id: int,
    drive_link: str,
    db: Session = Depends(get_db),
    current_user=Depends(get_teacher)
):
    """Upload question paper — must be 15 min before test"""
    tp = get_teacher_profile(current_user, db)
    test = db.query(Test).filter(Test.id == test_id, Test.teacher_id == tp.id).first()
    if not test:
        raise HTTPException(status_code=404, detail="Test not found")
    test.question_paper_link = drive_link
    test.status = TestStatus.active
    db.commit()
    return {"message": "Question paper uploaded! Students now have access.", "drive_link": drive_link}

@router.get("/tests", response_model=List[TestOut])
def get_tests(db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    tp = get_teacher_profile(current_user, db)
    return db.query(Test).filter(Test.teacher_id == tp.id).all()

# ===== DOUBTS =====
# R12.9. Read only reply metadata and lock the current owner immediately
# before writing. Prepare media before the lock, then recheck ownership.
def _reply_target(db, did, user_id, *, resolve=False, preflight=False):
    from sqlalchemy.orm import load_only
    owner = db.query(TeacherProfile.id).filter(TeacherProfile.user_id == user_id).scalar_subquery()
    cols = [Doubt.id, Doubt.teacher_id, Doubt.assigned_to_admin, Doubt.status]
    if not preflight:
        cols.extend([Doubt.student_id, Doubt.subject])
        if resolve:
            cols.extend([Doubt.topic, Doubt.answer, Doubt.answer_image_link, Doubt.created_at,
                         Doubt.resolved_at, Doubt.sla_snapshot])
    query = db.query(Doubt).options(load_only(*cols)).filter(
        Doubt.id == did, Doubt.teacher_id == owner)
    if not preflight:
        query = query.populate_existing().with_for_update()
    d = query.first()
    if not d or (not resolve and d.assigned_to_admin is not False):
        raise HTTPException(404, "Doubt not found")
    if d.assigned_to_admin:
        raise HTTPException(409, "This doubt is now with MVS Foundation.")
    if preflight and resolve and d.status == DoubtStatus.resolved:
        raise HTTPException(409, "This doubt already has an answer. Review it before sending again.")
    return d


def _reply_file_meta(mime, name):
    mime = str(mime or "application/octet-stream")[:100]
    if not re.fullmatch(r"[a-zA-Z0-9.+_-]+/[a-zA-Z0-9.+_-]+[; =,a-zA-Z0-9._+-]*", mime):
        mime = "application/octet-stream"
    # Headers for file downloads must be safe on all three portals.
    name = re.sub(r'[\x00-\x1f\x7f-\x9f"/\\]', '_', _hsafe(str(name or "attachment"))).strip()
    if not name or name.startswith("."):
        name = "attachment" + name
    return mime, name[:250]


def _reply_upload(raw, folder, mime):
    if not isinstance(raw, str) or not raw.strip():
        raise HTTPException(400, "Please choose a valid attachment.")
    try:
        value = __import__("r2_storage").normalize(raw, folder, mime)
    except Exception:
        value = None
    # Large inline files are permitted for the original answer (LONGTEXT),
    # but the attachment reference on a follow-up is a MySQL TEXT column.
    if not isinstance(value, str) or not value.strip() or (
            folder == "doubt-resp" and len(value.encode("utf-8")) > 65535):
        raise HTTPException(503, "Could not save the attachment. Please try again.")
    return value


def _notify_doubt_student(db, doubt, title, message, kind):
    from models import StudentProfile
    recipient = (db.query(User.id).join(StudentProfile, User.id == StudentProfile.user_id)
                 .filter(StudentProfile.id == doubt.student_id).scalar())
    # The models hook queues pushes after commit and discards them on rollback.
    if recipient is not None:
        db.add(Notification(user_id=recipient, title=title, message=message,
                            notif_type=kind, link=f"mvsnav:{doubt.id}"))


def _teacher_reply_thread(db, did, tid):
    from models import DoubtResponse as R
    # A current read avoids the earlier auth lookup's MySQL snapshot.
    rows = (db.query(R.id, R.role, R.author_name, R.author_teacher_id, R.body, R.created_at,
                     R.attach_mime, func.length(R.attach_key).label("has_attach"))
            .filter(R.doubt_id == did).order_by(R.created_at, R.id).with_for_update())
    return [{"id": r.id, "role": r.role, "author_name": r.author_name, "body": r.body,
             "mine": r.role == "teacher" and tid == r.author_teacher_id,
             "author_tid": r.author_teacher_id if r.role == "teacher" else None,
             "created_at": ist_iso(r.created_at), "has_attach": bool(r.has_attach),
             "attach_mime": r.attach_mime} for r in rows]


def _doubt_needs_attention(db, did):
    """FOLLOW-UP SYSTEM HATA DIYA: resolved doubt ab kabhi reopen nahi hota. Student
    dobara poochhna chahe to naya doubt banata hai. (Pehle student ka last message hone
    par 'New Follow-up' aata tha — ab nahi.)"""
    return False

def _doubt_owner_name(db, d):
    """v93: ab ye doubt kiski responsibility hai — uska display naam."""
    if getattr(d, "assigned_to_admin", False):
        return "MVS Foundation"
    tp = db.query(TeacherProfile).filter(TeacherProfile.id == d.teacher_id).first() if d.teacher_id else None
    return (tp.user.name if tp and tp.user else "Unassigned")

def _norm_subj(s):
    return (s or "").strip().lower()


def _teacher_doubt_course(tp, db, student_id):
    """Only resolve a doubt to a course shared by this learner and teacher."""
    from models import StudentProfile as S
    match = _teacher_directory_matcher(tp, db)
    sp = _directory_students(db).filter(S.id == student_id).first()
    level, courses = match(sp) if sp else ("", [])
    codes = {s["code"] for s in courses}

    def resolve(subject):
        course = match.catalog.resolve(subject, level) if codes else None
        return course if course and course["code"] in codes else None
    resolve.enrolled = bool(codes)
    resolve.display = match.catalog.display
    return resolve


def _teacher_claims(db, tp):
    """An unassigned Class 12 doubt must never be claimed via a Class 10 name."""
    from models import StudentProfile as S
    match = _teacher_directory_matcher(tp, db)
    if not match.owned:
        return []
    candidates = (_directory_students(db, Doubt.id.label("doubt_id"), Doubt.subject)
                  .join(Doubt, Doubt.student_id == S.id)
                  .filter(Doubt.teacher_id.is_(None), Doubt.assigned_to_admin.is_(False)))
    result = []
    for row in candidates.yield_per(500):
        level, courses = match(row)
        if courses and match.catalog.resolve(row.subject, level) in courses:
            result.append(row.doubt_id)
    return result



@router.post("/doubts/{did}/suggest")
def teacher_doubt_suggest(did: int, payload: dict, db: Session = Depends(get_db),
                         current_user=Depends(get_teacher)):
    """Read-only reply preview for a pending doubt. No student-facing side effects."""
    from doubt_drafts import suggest
    _reply_target(db, did, current_user.id, resolve=True, preflight=True)
    return suggest(db, did, current_user.id, "teacher", payload)


@router.get("/doubts")
def get_doubts(
    status: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user=Depends(get_teacher), summary: bool = False
):
    tp = _teacher_directory_scope(current_user, db)
    # blob columns (voice/image/attachment base64) list me load NAHI karte -> tez + kam RAM.
    # has_* neeche ek halki length-query se aata hai.
    _dfr = (defer(Doubt.image_b64), defer(Doubt.audio_b64),
            defer(Doubt.answer_audio_b64), defer(Doubt.answer_attach_b64))
    # Unassigned doubts (creation ke waqt koi teacher match nahi hua) — agar is teacher ke subject
    # ke hain to claim kar lo taaki panel pe dikhein. SPEED: ye ek WRITE-on-READ scan hai jo pehle
    # HAR load par chalta tha (unassigned doubts ka full scan + write + commit) -> doubt section
    # 40-50s slow. Ab per-teacher 90s throttle -> baar-baar open karne par ye heavy scan skip,
    # naya doubt max 90s me claim ho jaata hai (students ke doubts waise bhi creation par assign
    # hote hain; ye sirf fallback hai).
    import time as _tcl
    _CLAIM_TS = globals().setdefault("_DOUBT_CLAIM_TS", {})
    if (_tcl.time() - _CLAIM_TS.get(tp.id, 0)) > 90:
        _CLAIM_TS[tp.id] = _tcl.time()
        if len(_CLAIM_TS) > 2000:
            _CLAIM_TS.clear(); _CLAIM_TS[tp.id] = _tcl.time()
        # Compare only subjects, then claim still-unassigned rows atomically.
        # Another teacher may have claimed a row since it was selected.
        claim_ids = _teacher_claims(db, tp)
        for start in range(0,len(claim_ids),800):
            db.query(Doubt).filter(Doubt.id.in_(claim_ids[start:start+800]),
                Doubt.teacher_id.is_(None), Doubt.assigned_to_admin == False).update(
                {Doubt.teacher_id:tp.id},synchronize_session=False)
        if claim_ids:
            db.commit()
    own = db.query(Doubt).options(*_dfr).filter(Doubt.teacher_id == tp.id).all()
    away = (db.query(Doubt).options(*_dfr).filter(Doubt.assigned_by_teacher_id == tp.id, Doubt.teacher_id != tp.id).all())
    rows, seen = [], set()
    for d in own + away:
        if d.id in seen:
            continue
        seen.add(d.id)
        rows.append(d)
    if status:
        rows = [d for d in rows if (d.status.value if hasattr(d.status, "value") else d.status) == status]
    rows.sort(key=lambda d: (d.created_at or datetime.now()), reverse=True)
    # has_* flags — blob load kiye bina, sirf length se (ek-ek query, N+1 nahi)
    _rids = [d.id for d in rows]
    _img_ids, _voice_ids, _ans_voice_ids, _ans_file_ids = set(), set(), set(), set()
    if _rids:
        # attachment existence in ONE pass (was 4 queries each reading the heavy base64 blobs)
        for _i in range(0, len(_rids), 500):
            for did, il, al, aal, afl in db.query(
                    Doubt.id, func.length(Doubt.image_b64), func.length(Doubt.audio_b64),
                    func.length(Doubt.answer_audio_b64), func.length(Doubt.answer_attach_b64)
                ).filter(Doubt.id.in_(_rids[_i:_i + 500])):
                if il: _img_ids.add(did)
                if al: _voice_ids.add(did)
                if aal: _ans_voice_ids.add(did)
                if afl: _ans_file_ids.add(did)
    out = []
    # ---- batch-load taaki N+1 na ho (student names, thread responses, away-owner names) ----
    from models import DoubtResponse, StudentProfile, User as _U
    _sids = {d.student_id for d in rows if d.student_id}
    _sname_map = {}
    _sclass_map = {}
    def _cls_digit(v):
        import re as _r
        d = _r.sub(r"\D", "", str(v or ""))
        if "10" in d:
            return "10"
        if "12" in d:
            return "12"
        return d[:2] if d else ""
    if _sids:
        for sid, nm, _clv, _cnm in (db.query(StudentProfile.id, _U.name,
                                             StudentProfile.class_level, StudentProfile.class_name)
                        .join(_U, _U.id == StudentProfile.user_id)
                        .filter(StudentProfile.id.in_(_sids)).all()):
            _sname_map[sid] = nm or "Student"
            _sclass_map[sid] = _cls_digit(_clv or _cnm)
    _away_tids = {d.teacher_id for d in rows
                  if d.teacher_id and d.teacher_id != tp.id and not getattr(d, "assigned_to_admin", False)}
    _owner_map = {}
    if _away_tids:
        for tid2, nm in (db.query(TeacherProfile.id, _U.name)
                         .join(_U, _U.id == TeacherProfile.user_id)
                         .filter(TeacherProfile.id.in_(_away_tids)).all()):
            _owner_map[tid2] = nm or "Unassigned"
    _resp_map = {}
    for start in range(0,len(_rids),800):
        for r in (db.query(DoubtResponse.id,DoubtResponse.role,DoubtResponse.author_teacher_id,
                         DoubtResponse.author_name,DoubtResponse.created_at,DoubtResponse.body,
                         DoubtResponse.attach_mime,DoubtResponse.doubt_id,
                         func.length(DoubtResponse.attach_key).label("has_attach"))
                  .filter(DoubtResponse.doubt_id.in_(_rids[start:start+800]))
                  .order_by(DoubtResponse.created_at.asc(), DoubtResponse.id.asc())):
            _resp_map.setdefault(r.doubt_id, []).append(r)

    def _resp_json_for(did):
        o = []
        for r in _resp_map.get(did, []):
            mine = (r.role == "teacher") and (r.author_teacher_id == tp.id)
            o.append({"id": r.id, "role": r.role, "author_name": r.author_name,
                      "body": r.body, "mine": bool(mine),
                      "has_attach": bool(r.has_attach),
                      "attach_mime": getattr(r, "attach_mime", None),
                      "author_tid": (r.author_teacher_id if r.role == "teacher" else None),
                      "created_at": ist_iso(r.created_at)})
        return o

    import doubt_metrics as _dm
    _sla_now = _dm.sla_hours(db)
    _oh = _dm.office_cfg(db)
    for d in rows:
        sname = _sname_map.get(d.student_id, "Student")
        _rm = None
        if (d.status.value if hasattr(d.status, "value") else d.status) == "resolved" and d.resolved_at:
            _rm = _dm.metrics_for(d.created_at, d.resolved_at, getattr(d, "sla_snapshot", None), _sla_now, _oh)
        is_away = (d.teacher_id != tp.id) or bool(getattr(d, "assigned_to_admin", False))
        _owner = None
        if is_away:
            _owner = "MVS Foundation" if getattr(d, "assigned_to_admin", False) \
                else _owner_map.get(d.teacher_id, "Unassigned")
        out.append({"id": d.id, "student_name": sname, "student_id": d.student_id,
                    "student_class": _sclass_map.get(d.student_id, ""),
                    "subject": _subj_canon(d.subject), "topic": d.topic,
                    "question": d.question, "has_image": (d.id in _img_ids),
                    "attach_mime": d.attach_mime, "attach_name": d.attach_name,
                    "has_voice": (d.id in _voice_ids), "has_answer_voice": (d.id in _ans_voice_ids),
                    "has_answer_file": (d.id in _ans_file_ids), "answer_attach_mime": d.answer_attach_mime,
                    "answer": d.answer, "status": d.status.value if hasattr(d.status, "value") else d.status,
                    "created_at": ist_iso(d.created_at),
                    "resolved_at": ist_iso(d.resolved_at),
                    "assigned_away": is_away,
                    "assigned_to_name": _owner,
                    "needs_attention": False,
                    "resolve_metrics": _rm,
                    "responses": _resp_json_for(d.id)})
    if summary:
        return {"doubts": out, "sla_hours": _sla_now}
    return out

@router.post("/doubts/{doubt_id}/respond")
def teacher_doubt_respond(doubt_id: int, payload: dict, db: Session = Depends(get_db),
                          current_user=Depends(get_teacher)):
    """Post a follow-up without changing the original answer or resolution time."""
    from datetime import timezone
    from doubt_context import reply_preview
    from models import DoubtResponse
    expected = payload.get("expected_last_id")
    body = payload.get("body") or ""
    raw = payload.get("attach_b64")
    if not isinstance(body, str) or (expected is not None and
            (type(expected) is not int or expected < 0)):
        raise HTTPException(400, "Check your reply and try again.")
    body = body.strip()
    if not body and not raw:
        raise HTTPException(400, "Write a reply or attach a file.")
    if len(body.encode("utf-8")) > 65535:
        raise HTTPException(400, "Please shorten your reply.")
    conflict = "This conversation changed. Review the latest reply before sending again."
    key = mime = name = None
    if raw:
        _reply_target(db, doubt_id, current_user.id, preflight=True)
        if expected is not None:
            newest = db.query(func.max(DoubtResponse.id)).filter(DoubtResponse.doubt_id == doubt_id).scalar()
            if (newest or 0) != expected:
                raise HTTPException(409, conflict)
        mime, name = _reply_file_meta(payload.get("attach_mime") or "image/jpeg", payload.get("attach_name"))
        key = _reply_upload(raw, "doubt-resp", mime)
    d = _reply_target(db, doubt_id, current_user.id)
    thread = _teacher_reply_thread(db, d.id, d.teacher_id)
    last = max(thread, key=lambda item: item["id"], default=None)
    last_id = last["id"] if last else 0
    replay = expected is not None and expected != last_id
    if replay:
        # A lost confirmation can be acknowledged without repeating a notification.
        if not (last and last["mine"] and not key and not last["has_attach"] and last["body"] == body
                and expected == max((r["id"] for r in thread if r["id"] != last_id), default=0)):
            raise HTTPException(409, conflict)
    else:
        now = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)
        reply = DoubtResponse(doubt_id=d.id, role="teacher", author_name=current_user.name,
                              author_teacher_id=d.teacher_id, body=body, attach_key=key,
                              attach_mime=mime, attach_name=name, created_at=now)
        db.add(reply)
        _notify_doubt_student(db, d, "💬 New Reply on Your Doubt",
                              f"{current_user.name} added a reply on your {d.subject or ''} doubt: "
                              f"{reply_preview(body) or 'sent an attachment'}", "doubt")
        db.flush()
        last_id = reply.id
        thread.append({"id": last_id, "role": "teacher", "author_name": reply.author_name,
                       "body": body, "mine": True, "author_tid": d.teacher_id,
                       "created_at": ist_iso(now), "has_attach": bool(key), "attach_mime": mime})
    db.commit()
    return {"message": "Reply added", "responses": thread, "reply_id": last_id, "replayed": replay}


def _student_chat_payload(db, student_id, subjects=None, *, teacher=None):
    """Ek student ke doubts + poore threads + media flags — WhatsApp-style chat
    view ke liye (teacher + admin dono use karte hain). created_at ASC (purana pehle).
    Media blobs load NAHI karte — sirf has_* flags length se. Role-neutral: frontend
    apne role ke hisaab se media URLs banata hai.
    subjects=None -> SAARE subjects (admin view). subjects=[...] -> sirf un subjects ke
    doubts (teacher view): teacher ko doosre subject ke teacher wale doubts nahi dikhne."""
    from models import Doubt, DoubtResponse, StudentProfile, User as _U
    sp = (db.query(_U.name,func.length(StudentProfile.photo_b64))
          .select_from(StudentProfile).outerjoin(_U,_U.id==StudentProfile.user_id)
          .filter(StudentProfile.id==student_id).first())
    name = (sp[0] if sp and sp[0] else "Student")
    has_photo = bool(sp and sp[1])
    ds = (db.query(Doubt).options(defer(Doubt.image_b64), defer(Doubt.audio_b64),
            defer(Doubt.answer_audio_b64), defer(Doubt.answer_attach_b64))
          .filter(Doubt.student_id == student_id)
          .order_by(Doubt.created_at.asc(), Doubt.id.asc()).all())
    # Teacher view -> sirf apne subject(s) ke doubts (history me bhi). Admin -> subjects=None -> sab.
    if teacher is not None:
        # Keep any explicitly assigned or transferred thread that this teacher
        # can already see in the inbox. Directory access alone is class scoped.
        course = _teacher_doubt_course(teacher, db, student_id)
        ds = [d for d in ds if d.teacher_id == teacher.id or
              d.assigned_by_teacher_id == teacher.id or course(d.subject)]
        if not ds and not course.enrolled:
            raise HTTPException(403, "No accessible doubts for this student.")
        has_photo = has_photo and course.enrolled and _teacher_sees_students(teacher, db)
    elif subjects is not None:
        _allow = {_subj_norm(s) for s in (subjects or []) if s}
        ds = [d for d in ds if _subj_norm(d.subject) in _allow]
    rids = [d.id for d in ds]
    img, voice, av, af = set(), set(), set(), set()
    rmap, owners = {}, {}
    teacher_ids = sorted({d.teacher_id for d in ds if d.teacher_id and not d.assigned_to_admin})
    for start in range(0,len(teacher_ids),800):
        owners.update(dict(db.query(TeacherProfile.id,_U.name).join(_U,_U.id==TeacherProfile.user_id)
                           .filter(TeacherProfile.id.in_(teacher_ids[start:start+800])).all()))
    for start in range(0,len(rids),800):
        ids = rids[start:start+800]
        for did, il, vl, al, fl in db.query(Doubt.id,func.length(Doubt.image_b64),
                func.length(Doubt.audio_b64),func.length(Doubt.answer_audio_b64),
                func.length(Doubt.answer_attach_b64)).filter(Doubt.id.in_(ids)):
            if il: img.add(did)
            if vl: voice.add(did)
            if al: av.add(did)
            if fl: af.add(did)
        for r in (db.query(DoubtResponse).options(defer(DoubtResponse.attach_key))
                  .filter(DoubtResponse.doubt_id.in_(ids))
                  .order_by(DoubtResponse.created_at.asc(), DoubtResponse.id.asc())):
            rmap.setdefault(r.doubt_id, []).append({
                "id": r.id, "role": r.role, "author_name": r.author_name,
                "author_tid": (r.author_teacher_id if r.role == "teacher" else None),
                "body": r.body, "created_at": ist_iso(r.created_at)})
    out, resolved_n = [], 0
    for d in ds:
        st = d.status.value if hasattr(d.status, "value") else d.status
        if st == "resolved":
            resolved_n += 1
        matched = course(d.subject) if teacher is not None else None
        out.append({
            "id": d.id, "subject": course.display(matched) if matched else _subj_canon(d.subject),
            "topic": d.topic, "question": d.question or "", "answer": d.answer or "",
            "status": st, "owner": ("MVS Foundation" if d.assigned_to_admin else owners.get(d.teacher_id,"Unassigned")),
            "created_at": ist_iso(d.created_at), "answered_at": ist_iso(d.resolved_at),
            "has_image": (d.id in img), "has_voice": (d.id in voice),
            "has_answer_voice": (d.id in av), "has_answer_file": (d.id in af),
            "attach_mime": d.attach_mime, "attach_name": d.attach_name,
            "answer_attach_mime": d.answer_attach_mime, "answer_attach_name": d.answer_attach_name,
            "responses": rmap.get(d.id, []),
        })
    return {"student_id": student_id, "name": name, "has_photo": has_photo,
            "total": len(out), "resolved": resolved_n, "doubts": out}


# Doubt notification types — clear chat ke waqt in dono users ke notification section se hatti hain.
_DOUBT_NTYPES = ["new_doubt", "doubt", "doubt_resolved", "doubt_reply", "doubt_reassigned"]


def _clear_student_subject_doubts(db, student_id, subject, restrict_subjects=None, *, course=None):
    """WhatsApp-style 'Clear chat' — ek student ke EK subject ke SAARE doubts + unke poore
    threads (DoubtResponse) permanently delete. doubts/doubt_responses dono portals (student +
    teacher) ke liye SAME rows hain -> delete karte hi dono taraf se chat clear ho jaata hai.
    Saath me un doubts se judi notifications (dono user ke notification section se) bhi hatti hain.

    restrict_subjects=None -> admin (koi bhi subject). restrict_subjects=[...] -> teacher: sirf
    apne subject(s) ka clear kar sakta hai (doosre subject wale teacher ki chat ko nahi)."""
    from models import (Doubt, DoubtResponse, StudentProfile, Notification,
                        TeacherProfile, User as _U)
    sp = db.query(StudentProfile.user_id).filter(StudentProfile.id == student_id).first()
    if not sp:
        return {"ok": False, "error": "Student not found", "deleted": 0}
    tgt = _subj_norm(subject or "")
    if not tgt:
        return {"ok": False, "error": "Subject required", "deleted": 0}
    if restrict_subjects is not None:
        _allow = {_subj_norm(s) for s in (restrict_subjects or []) if s}
        if tgt not in _allow:
            return {"ok": False, "error": "You can only clear your own subject's chat.", "deleted": 0}

    query = db.query(Doubt.id, Doubt.subject, Doubt.teacher_id).filter(Doubt.student_id == student_id)
    if course is not None:
        target = course(subject)
        if not target:
            raise HTTPException(403, "You can only clear a subject you teach this student.")
        ds = [d for d in query if course(d.subject) == target]
        canon = target["name"]
    else:
        ds = [d for d in query if _subj_norm(d.subject) == tgt]
        canon = _subj_canon(subject) or subject
    if not ds:
        return {"ok": True, "deleted": 0, "subject": canon}
    ids = [d.id for d in ds]

    # Notification cleanup ke liye involved users: student + in doubts ke owning teacher(s).
    student_uid = sp.user_id
    user_ids = set()
    if student_uid:
        user_ids.add(student_uid)
    _tpids = {d.teacher_id for d in ds if d.teacher_id}
    if _tpids:
        for tp in db.query(TeacherProfile.user_id).filter(TeacherProfile.id.in_(list(_tpids))).all():
            if tp.user_id:
                user_ids.add(tp.user_id)

    # 1) Thread replies delete.
    db.query(DoubtResponse).filter(DoubtResponse.doubt_id.in_(ids)).delete(synchronize_session=False)

    # 2) Notifications delete.
    #    (a) PRECISE — har doubt notification ab 'mvsnav:<doubt_id>' deep-link rakhti hai.
    links = ["mvsnav:%s" % i for i in ids]
    if user_ids and links:
        db.query(Notification).filter(
            Notification.user_id.in_(list(user_ids)),
            Notification.link.in_(links)).delete(synchronize_session=False)
    #    (b) LEGACY safety-net — purani doubt notifications (jinme deep-link nahi tha) sirf
    #        STUDENT ke notification section se, subject-match karke. Student-only isliye ki
    #        student ki saari is-subject doubt notifications ab stale hain (hum ne us subject ke
    #        saare doubts delete kar diye). Teacher par subject-match NAHI karte — warna doosre
    #        students ke same-subject notifications bhi galti se hat jaate.
    # A name-only pattern cannot distinguish Science from Social Science.
    if student_uid and course is None:
        for pat in ("%" + canon + " doubt%", canon + " —%", "%" + canon + " —%",
                    "%" + (subject or "") + " doubt%"):
            if not pat.strip("% —"):
                continue
            db.query(Notification).filter(
                Notification.user_id == student_uid,
                Notification.notif_type.in_(_DOUBT_NTYPES),
                Notification.message.ilike(pat)).delete(synchronize_session=False)

    # 3) Doubts delete (dono portal se chat gayab).
    db.query(Doubt).filter(Doubt.id.in_(ids)).delete(synchronize_session=False)
    db.commit()
    return {"ok": True, "deleted": len(ids), "subject": canon}


@router.post("/doubts/clear")
def teacher_clear_doubts(payload: dict = Body(...), db: Session = Depends(get_db),
                         current_user=Depends(get_teacher)):
    """Teacher: ek student ke apne subject ki poori doubt-chat clear kare (dono portal + notifications)."""
    tp = get_teacher_profile(current_user, db)
    sid = payload.get("student_id")
    subject = (payload.get("subject") or "").strip()
    if not sid or not subject:
        raise HTTPException(400, "student_id and subject required")
    try:
        student_id = int(sid)
    except (ValueError, TypeError):
        raise HTTPException(422, "Invalid student ID.")
    course = _teacher_doubt_course(tp, db, student_id)
    return _clear_student_subject_doubts(db, student_id, subject, course=course)


# ============ BULK UPLOAD PARSER (Excel -> questions, WITH embedded images) ============
# SheetJS (frontend) embedded images nahi padh sakta, isliye .xlsx ko yahan openpyxl se parse
# karte hain: text columns + jo pictures teacher ne row par daali hain (Insert > Picture) unhe
# anchor row/col se sahi question par map karke base64 data-URL me return karte hain. Yahi flow
# DPP, Mission 75 (subjective) aur Objective (MCQ) teeno ke liye.

def _bp_norm_head(s):
    import re as _re
    return _re.sub(r"[^a-z0-9]", "", str(s or "").strip().lower())


def _bp_img_to_dataurl(raw_bytes):
    """Embedded image bytes -> compressed JPEG/PNG data-URL (editor image_b64 format)."""
    import io as _io
    import base64 as _b64
    try:
        from PIL import Image as _Image
        im = _Image.open(_io.BytesIO(raw_bytes))
        has_alpha = (im.mode in ("RGBA", "LA")) or (im.mode == "P" and "transparency" in im.info)
        if has_alpha:
            im = im.convert("RGBA")
            bg = _Image.new("RGBA", im.size, (255, 255, 255, 255))
            bg.alpha_composite(im)
            im = bg.convert("RGB")
        elif im.mode != "RGB":
            im = im.convert("RGB")
        _MAX = 1500
        if max(im.size) > _MAX:
            im.thumbnail((_MAX, _MAX))
        out = _io.BytesIO()
        im.save(out, format="JPEG", quality=82, optimize=True)
        return "data:image/jpeg;base64," + _b64.b64encode(out.getvalue()).decode("ascii")
    except Exception:
        try:
            return "data:image/png;base64," + _b64.b64encode(raw_bytes).decode("ascii")
        except Exception:
            return None


def _bp_images_by_row(ws):
    """{data_row_index(0-based among DATA rows) -> [(col, data_url), ...]} for floating images."""
    out = {}
    for img in list(getattr(ws, "_images", []) or []):
        try:
            anchor = getattr(img, "anchor", None)
            frm = getattr(anchor, "_from", None)
            if frm is None:
                continue
            arow = int(getattr(frm, "row", -1))   # 0-based; header is row 0
            acol = int(getattr(frm, "col", 0))
            if arow <= 0:
                continue  # on/above header -> ignore
            try:
                data = img._data()
            except Exception:
                data = getattr(img, "ref", None)
                data = data.getvalue() if hasattr(data, "getvalue") else None
            if not data:
                continue
            url = _bp_img_to_dataurl(data)
            if not url:
                continue
            out.setdefault(arow - 1, []).append((acol, url))
        except Exception:
            continue
    for k in out:
        out[k].sort(key=lambda t: t[0])
    return out


# Excel can store powers as font runs rather than Unicode characters. Flatten
# only after preserving their meaning, including minus signs and ion charges.
_BP_SCRIPTS = {
    "superscript": ("^", str.maketrans("0123456789+-−=()n", "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁻⁼⁽⁾ⁿ")),
    "subscript": ("_", str.maketrans("0123456789+-−=()x", "₀₁₂₃₄₅₆₇₈₉₊₋₋₌₍₎ₓ")),
}


def _bp_cell_text(value):
    # openpyxl CellRichText is a list of strings and TextBlocks.
    if not isinstance(value, list):
        return value
    from itertools import groupby
    parts = []
    for style, runs in groupby(value, lambda r: getattr(getattr(r, "font", None), "vertAlign", None)):
        text = "".join(map(str, runs))
        if style in _BP_SCRIPTS and text.strip():
            marker, digits = _BP_SCRIPTS[style]
            label = text.strip().replace("–", "−").replace("‐", "−")
            text = text.replace("–", "−").replace("‐", "−")
            if all(ord(c) in digits for c in label):
                text = text.translate(digits)
            elif not all(c in "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾ⁿ₀₁₂₃₄₅₆₇₈₉₊₋₌₍₎ₓ" for c in label):
                text = text.replace(label, marker + "{" + label + "}", 1)
        parts.append(text)
    return "".join(parts)


# Only convert Excel's typed cells. Never evaluate formulas or interpret a
# teacher's text as a number. Preserve displayed units / precision in answers.
def _bp_datetime(value, fmt):
    from datetime import time
    if isinstance(value, timedelta):
        seconds = round(value.total_seconds())
        h, rem = divmod(abs(seconds), 3600)
        return ("-" if seconds < 0 else "") + f"{h}:{rem // 60:02}:{rem % 60:02}"
    fmt = re.sub(r"\[\$[^\]]*\]", "", fmt.split(";")[0])
    if not re.search(r"[dmyhs]", fmt, re.I):
        return value.isoformat()
    date_part = value if isinstance(value, date) else date(1900, 1, 1)
    clock = value if isinstance(value, (time, datetime)) else time()
    ampm = re.search("am/pm|a/p", fmt, re.I)
    def token(m):
        text = m[0].lower()
        n = len(text)
        if text.startswith('"'):
            return m[0][1:-1]
        if text.startswith("\\"):
            return m[0][1:]
        if text.startswith("."):
            return "." + f"{clock.microsecond:06d}"[:n-1]
        if text in ("am/pm", "a/p"):
            return ("AM" if clock.hour < 12 else "PM")[:1 if n == 3 else 2]
        if text[0] == "y":
            return date_part.strftime("%Y" if n > 2 else "%y")
        if text[0] == "d":
            return date_part.strftime("%A" if n >= 4 else "%a") if n > 2 else str(date_part.day).zfill(n)
        if text[0] == "h":
            return str((clock.hour % 12 or 12) if ampm else clock.hour).zfill(n)
        if text[0] == "s":
            return str(clock.second).zfill(n)
        if re.search("h+[^ymd]*$", fmt[:m.start()], re.I) or re.match(":?s", fmt[m.end():], re.I):
            return str(clock.minute).zfill(n)
        if n == 5:
            return date_part.strftime("%B")[:1]
        return date_part.strftime("%B" if n >= 4 else "%b") if n > 2 else str(date_part.month).zfill(n)
    return re.sub(r'"[^"]*"|\\.|am/pm|a/p|y+|m+|d+|h+|s+|(?<=s)\.0{1,6}', token, fmt, flags=re.I)


def _bp_number(value, fmt):
    from decimal import Decimal, ROUND_HALF_UP, localcontext
    if fmt.lower() in ("", "general", "@"):
        return str(value)[:-2] if str(value).endswith(".0") else str(value)
    # Some openpyxl releases omit the three section separators in
    # their definition of the built-in accounting format (format 44).
    if fmt.startswith('_("$"*') and ";" not in fmt:
        from openpyxl.styles.numbers import BUILTIN_FORMATS
        if fmt == BUILTIN_FORMATS.get(44):
            fmt = r'_("$"* #,##0.00_);_("$"* \(#,##0.00\);_("$"* "-"??_);_(@_)'
    sections = re.split(r'(?<!\\);(?=(?:[^"]*"[^"]*")*[^"]*$)', fmt)
    index = 2 if value == 0 and len(sections) > 2 else int(value < 0 and len(sections) > 1)
    section = re.sub(r"[_*].", "", sections[index])  # accounting padding
    section = re.sub(r"\[\$([^]\-]*)[^]]*\]", r"\1", section)
    section = re.sub(r"\[(?:black|blue|cyan|green|magenta|red|white|yellow|color\s*\d+)\]", "", section, flags=re.I)
    def literal(t):
        return re.sub(r'"([^"]*)"|\\(.)', lambda m: m[1] if m[1] is not None else m[2], t)
    # Mask quoted strings while finding the numeric field; "m/s2" and
    # escaped percent signs are units, not additional numeric placeholders.
    mask = re.sub(r'"[^"]*"|\\.', lambda m: " " * len(m[0]), section)
    fields = list(re.finditer(r"(?:#\s+)?[0#?,]+(?:/[?0-9]+|(?:\.[0#?]+)?(?:[Ee][+-]0+)?)", mask))
    if not fields and index == 2 and literal(section).strip():
        return literal(section).strip()
    if len(fields) != 1 or "[" in mask:
        raise ValueError("unsupported Excel format")
    m = fields[0]
    prefix, suffix = literal(section[:m.start()]), literal(section[m.end():])
    code = m[0].upper()
    sign = "-" if value < 0 and index == 0 else ""
    with localcontext() as ctx:
        ctx.prec, ctx.rounding = 350, ROUND_HALF_UP
        x = abs(Decimal(str(value))) * 100 ** mask.count("%")
        if "/" in code:
            from fractions import Fraction
            den = code.split("/")[1]
            if not 1 <= len(den) <= 6:
                raise ValueError("fraction format")
            if "?" in den:
                f = Fraction(x).limit_denominator(10 ** len(den) - 1)
                num, den = f.numerator, f.denominator
            else:
                den = int(den)
                num = round(x * den)
            whole, num = divmod(num, den) if " " in code else (0, num)
            out = (str(whole) + " " if whole and num else "") + (f"{num}/{den}" if num else str(whole))
        elif "E" in code:
            base, exp = code.split("E")
            step = len(base.split(".")[0])
            power = (x.adjusted() // step) * step if x else 0
            places = len(base.partition(".")[2])
            mantissa = f"{x.scaleb(-power):.{places}f}"
            if Decimal(mantissa) >= 10 ** step:
                mantissa, power = f"{1:.{places}f}", power + step
            out = mantissa + "E" + ("-" if power < 0 else exp[0].replace("-", "")) + str(abs(power)).zfill(len(exp)-1)
        elif index == 2 and not code.strip("?"):
            out = ""
        else:
            if code.endswith(","):
                x /= 1000 ** (len(code) - len(code.rstrip(",")))
                code = code.rstrip(",")
            left, _, right = code.partition(".")
            whole, _, frac = f"{x:.{len(right)}f}".partition(".")
            whole = whole.zfill(left.count("0"))
            if "," in left:
                width = 2 if re.search(r",[#0]{2},[#0]{3}$", left) else 3
                groups = [whole[-3:]]
                whole = whole[:-3]
                while whole:
                    groups.append(whole[-width:])
                    whole = whole[:-width]
                whole = ",".join(reversed(groups))
            frac = frac.rstrip("0").ljust(right.count("0"), "0")
            out = whole + ("." + frac if frac else "")
    return (sign + prefix + out + suffix).strip()


def _bp_display(cell):
    from datetime import time
    v = cell.value
    if cell.data_type == "e":
        raise ValueError("Excel error")
    if isinstance(v, bool):
        return "TRUE" if v else "FALSE"
    if isinstance(v, (date, time, timedelta)):
        return _bp_datetime(v, cell.number_format)
    if isinstance(v, (int, float)):
        return _bp_number(v, cell.number_format)
    return _bp_cell_text(v)


def _bp_duplicate(choices):
    from unicodedata import normalize
    # No lowercasing or NFKC: m/M and 2/² are distinct.
    high, low = "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻", "₀₁₂₃₄₅₆₇₈₉₊₋"
    def digits(m):
        alphabet, mark = (high, "^") if m[0][0] in high else (low, "_")
        return mark + m[0].translate(str.maketrans(alphabet, "0123456789+-"))
    def visible(v):
        text = " ".join(normalize("NFC", v).split())
        text = re.sub(r"[⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻]+|[₀-₉₊₋]+", digits, text)
        return re.sub(r"([\^_])(?:\{([+−-]?\d+)\}|\(([+−-]?\d+)\)|([+−-]?\d+))",
                      lambda m: m[1] + (m[2] or m[3] or m[4]).replace("−", "-"), text)
    clean = [visible(v) for v in choices if v]
    return len(set(clean)) != len(clean)


def _bp_answer_index(key, primary, translated):
    # Never infer the key from a prefix such as the 1 in "10⁻⁹ M".
    keys = {ch: i for i, ch in enumerate("ABCD")}
    keys.update({str(i + 1): i for i in range(4)})
    choices = list(zip(primary, translated or [""]*4))
    matches = {i for i, pair in enumerate(choices) if key and key in pair}
    if key.upper() in keys:
        i = keys[key.upper()]
        if key.isdigit() and matches - {i}:
            return None
        return i
    if matches:
        return next(iter(matches)) if len(matches) == 1 else None
    label = re.fullmatch(r"\(?([A-D1-4])(?:[)\]:]\s*|\.(?:\s+|$)|(?<=[A-D])\.\s*|\s*-\s+|\s+)(.*)", key, re.I | re.S)
    if label:
        i = keys[label[1].upper()]
        if not label[2] or label[2].strip() in choices[i]:
            return i
    return None



def _bp_pick(cell_map, header_norm, names):
    for nm in names:
        idx = header_norm.get(_bp_norm_head(nm))
        if idx is not None:
            v = cell_map.get(idx)
            if v is not None and str(v).strip() != "":
                return str(v).strip()
    return ""


@router.post("/bulk-parse")
async def teacher_bulk_parse(file: UploadFile = File(...), kind: str = Form("subjective"),
                             current_user=Depends(get_teacher)):
    """Parse an uploaded .xlsx (text + embedded images) into questions for the review editor.
    kind: 'mcq' (Objective) or 'subjective' (DPP / Mission 75)."""
    raw = await file.read()
    fn = (file.filename or "").lower()
    if not raw:
        raise HTTPException(400, "Empty file")
    if not fn.endswith(".xlsx"):
        raise HTTPException(400, "Please upload a .xlsx file (image support needs the .xlsx format).")
    # Loading a workbook and decoding images are synchronous, CPU-heavy work.
    # Keep the event loop free to serve other users during a large upload.
    from fastapi.concurrency import run_in_threadpool
    return await run_in_threadpool(_bp_parse_book, raw, kind)


def _bp_parse_book(raw, kind):
    from io import BytesIO
    from openpyxl import load_workbook
    from inspect import signature
    kwargs = {"rich_text": True} if "rich_text" in signature(load_workbook).parameters else {}
    try:
        wb = load_workbook(BytesIO(raw), keep_links=False, **kwargs)
    except Exception as exc:
        raise HTTPException(400, "Could not read the Excel file: %s" % str(exc)[:120])
    # Work only with populated cells. Iterating the rectangular dimensions
    # of a template formatted all the way to row 1,048,576 can hang uploads.
    if not wb.worksheets:
        raise HTTPException(400, "This workbook has no worksheets. Use the Excel template.")
    ws = wb.worksheets[0]
    rows = {}
    for (rn, col), cell in ws._cells.items():
        if cell.value is not None:
            rows.setdefault(rn, {})[col-1] = cell
    empty = {"ok": [], "bad": [], "count": 0, "hi_count": 0, "img_count": 0}
    if not rows:
        return empty
    question_heads = {"question", "questionenglish", "questionhindi", "hindiquestion",
                      "q", "questionimage", "questionimage1", "qimage", "image"}
    header_row = None
    for rn in sorted(rows)[:20]:
        heads = [_bp_norm_head(c.value) for c in rows[rn].values()]
        if question_heads.intersection(heads) and len(set(heads) - question_heads - {""}) >= 1:
            header_row = rn
            break
    if header_row is None:
        return dict(empty, bad=[{"row": min(rows), "reason": "Question column missing. Use the template on the first sheet."}])
    header_norm = {}
    for i, cell in rows[header_row].items():
        hn = _bp_norm_head(cell.value)
        if hn:
            if hn in header_norm:
                return dict(empty, bad=[{"row": header_row, "reason": "Duplicate header at " + cell.coordinate + ". Use one column per field."}])
            header_norm[hn] = i

    # Openpyxl never calculates formulas. Read the saved results only when
    # they are needed. An absent result is different from an empty input.
    data_cols = {col for name, col in header_norm.items() if name in {"q", "a", "b", "c", "d", "maxmarks"}
                 or name.startswith(("question", "hindi", "option", "answer", "model", "correct",
                                     "solution", "explanation", "mark"))}
    cached = None
    if any(cell.data_type == "f" for rn, row in rows.items() if rn > header_row
           for i, cell in row.items() if i in data_cols):
        try:
            cached = load_workbook(BytesIO(raw), data_only=True, keep_links=False, **kwargs).worksheets[0]
        except Exception:
            raise HTTPException(400, "Recalculate the workbook in Excel, save and upload it again.")
    imgs_by_row = _bp_images_by_row(ws)

    # image columns (far right) -> field snapping
    def _img_col(names):
        for nm in names:
            idx = header_norm.get(_bp_norm_head(nm))
            if idx is not None:
                return idx
        return None
    q_img_col = _img_col(["Question Image", "Question Image 1", "Image", "Q Image"])
    a_img_col = _img_col(["Answer Image", "Model Answer Image", "Diagram Image", "Diagram", "Solution Image"])
    q_img2_col = _img_col(["Question Image 2", "Part B Image", "Image 2"])

    def _assign_images(row_imgs):
        """Return (question_img, answer_img, alt_img) from a row's images, snapped by column
        when image columns exist, else by order."""
        qd = ad = altd = None
        cols = [c for c in (q_img_col, a_img_col, q_img2_col) if c is not None]
        if cols and row_imgs:
            used = set()
            for (c, url) in row_imgs:
                # nearest declared image column
                best = min(cols, key=lambda ic: abs(ic - c))
                if best == q_img_col and qd is None:
                    qd = url
                elif best == a_img_col and ad is None:
                    ad = url
                elif best == q_img2_col and altd is None:
                    altd = url
                else:
                    # column already filled -> spill into next empty in order
                    if qd is None: qd = url
                    elif ad is None: ad = url
                    elif altd is None: altd = url
                used.add(c)
            return qd, ad, altd
        # no declared columns -> order: 1st question, 2nd answer, 3rd alt
        urls = [u for (_c, u) in row_imgs]
        if len(urls) > 0: qd = urls[0]
        if len(urls) > 1: ad = urls[1]
        if len(urls) > 2: altd = urls[2]
        return qd, ad, altd

    ok, bad = [], []
    for rn in sorted(set(rows) | {i + 2 for i in imgs_by_row}):
        if rn <= header_row:
            continue
        cell_map = {}
        error = None
        for i, cell in rows.get(rn, {}).items():
            if i not in data_cols:
                continue
            if cell.data_type == "f":
                value_cell = cached.cell(rn, i+1)
                if value_cell.value is None:
                    error = (cell.coordinate + " has an unsaved formula result. Recalculate and save in Excel, "
                             "or set the cell to Text and enter the equation again.")
                    break
                cell = value_cell
            if cell.data_type == "e":
                error = cell.coordinate + " contains an Excel error. Correct the formula or enter the intended text."
                break
            try:
                cell_map[i] = _bp_display(cell)
            except (ValueError, TypeError, ArithmeticError, IndexError):
                error = cell.coordinate + " has an unsupported number format. Enter the displayed value as Text."
                break
        if error:
            bad.append({"row": rn, "reason": error})
            continue
        row_imgs = imgs_by_row.get(rn-2, [])

        q_img, a_img, alt_img = _assign_images(row_imgs)
        q_en = _bp_pick(cell_map, header_norm, ["Question (English)", "Question English", "Question", "Q"])
        q_hi = _bp_pick(cell_map, header_norm, ["Question (Hindi)", "Question Hindi", "Hindi Question"])

        score = _bp_pick(cell_map, header_norm, ["Marks", "Mark", "Max Marks"]) or "1"
        if not re.fullmatch(r"\+?[0-9]{1,9}(?:\.0+)?", score) or int(score.split(".")[0]) < 1:
            bad.append({"row": rn, "reason": "Marks must be a positive whole number, or leave blank for 1."})
            continue
        marks = int(score.split(".")[0])

        if kind == "mcq":
            oa = _bp_pick(cell_map, header_norm, ["Option A (English)", "Option A", "A"])
            ob = _bp_pick(cell_map, header_norm, ["Option B (English)", "Option B", "B"])
            oc = _bp_pick(cell_map, header_norm, ["Option C (English)", "Option C", "C"])
            od = _bp_pick(cell_map, header_norm, ["Option D (English)", "Option D", "D"])
            oah = _bp_pick(cell_map, header_norm, ["Option A (Hindi)"])
            obh = _bp_pick(cell_map, header_norm, ["Option B (Hindi)"])
            och = _bp_pick(cell_map, header_norm, ["Option C (Hindi)"])
            odh = _bp_pick(cell_map, header_norm, ["Option D (Hindi)"])
            key = _bp_pick(cell_map, header_norm, ["Correct Answer", "Correct Option", "Correct", "Answer"])
            # LANGUAGE-FLEXIBLE: row valid agar question + 4 options KISI EK language (English
            # YA Hindi) me pure ho. Hindi-subject teacher sirf Hindi columns bhar sakti hai.
            en_opts = [oa, ob, oc, od]
            hi_opts = [oah, obh, och, odh]
            has_en = all(en_opts)
            has_hi = all(hi_opts)
            if not (q_en or q_hi) and not q_img:
                if any(en_opts) or any(hi_opts):
                    bad.append({"row": rn, "reason": "missing question (add question text or a Question Image)"})
                continue
            if not has_en and not has_hi:
                bad.append({"row": rn, "reason": "all 4 options required (English ya Hindi — kisi ek bhasha me pure)"})
                continue
            prim_q = q_en or q_hi
            prim_opts = [en or hi for en, hi in zip(en_opts, hi_opts)]
            sec_q = q_hi or None
            sec_opts = hi_opts if any(hi_opts) else None
            if _bp_duplicate(prim_opts) or _bp_duplicate([hi or en for hi, en in zip(hi_opts, prim_opts)]):
                bad.append({"row": rn, "reason": "Repeated options. Check English and Hindi choices including powers and units."})
                continue
            ci = _bp_answer_index(key, prim_opts, sec_opts)
            if ci is None:
                bad.append({"row": rn, "reason": "Missing or ambiguous Correct Answer. Use A, B, C or D."})
                continue
            if len(prim_opts[ci]) > 255:
                bad.append({"row": rn, "reason": "Correct option exceeds 255 characters. Move details to Explanation."})
                continue
            explanation = _bp_pick(cell_map, header_norm, ["Explanation (English)", "Explanation", "Solution (English)", "Solution"])
            explanation_hi = _bp_pick(cell_map, header_norm, ["Explanation (Hindi)", "Solution (Hindi)", "Hindi Explanation"])
            ok.append({
                "question_text": prim_q, "max_marks": marks or 1,
                "options": prim_opts, "correct_option": prim_opts[ci],
                "question_text_hi": sec_q, "options_hi": sec_opts,
                "explanation": explanation or explanation_hi or None, "explanation_hi": explanation_hi or None,
                "image_b64": q_img, "alt_image_b64": (a_img or alt_img),
            })
        else:
            a_en = _bp_pick(cell_map, header_norm, ["Model Answer (English)", "Model Answer English", "Model Answer", "Answer (English)", "Answer English", "Answer", "Model"])
            a_hi = _bp_pick(cell_map, header_norm, ["Model Answer (Hindi)", "Model Answer Hindi", "Answer (Hindi)", "Answer Hindi", "Hindi Answer"])
            # LANGUAGE-FLEXIBLE: question + model answer KISI EK bhasha me ho to valid.
            if not (q_en or q_hi) and not q_img:
                if a_en or a_hi:
                    bad.append({"row": rn, "reason": "missing question (add question text or a Question Image)"})
                continue
            if not a_en and not a_hi and not a_img:
                bad.append({"row": rn, "reason": "model answer required (English ya Hindi)"})
                continue
            if q_en:
                prim_q, sec_q = q_en, (q_hi or None)
            else:
                prim_q, sec_q = (q_hi or q_en), (q_hi or None)   # Hindi-only
            if a_en:
                prim_a, sec_a = a_en, (a_hi or None)
            else:
                prim_a, sec_a = (a_hi or None), (a_hi or None)   # Hindi-only answer
            ok.append({
                "question_text": prim_q, "max_marks": marks or 1,
                "model_answer": prim_a, "model_answer_hi": sec_a,
                "question_text_hi": sec_q,
                "image_b64": q_img, "alt_image_b64": alt_img, "model_answer_image": a_img,
            })

    hi_count = sum(1 for q in ok if q.get("question_text_hi"))
    img_count = sum(1 for q in ok if q.get("image_b64") or q.get("model_answer_image") or q.get("alt_image_b64"))
    return {"ok": ok, "bad": bad, "count": len(ok), "hi_count": hi_count, "img_count": img_count}


@router.get("/student-doubts")
def teacher_student_doubts(student_id: int, db: Session = Depends(get_db),
                           current_user=Depends(get_teacher)):
    """Ek student ke doubts (chat history) — teacher naam pe click kare to WhatsApp-
    style chat khule. Sirf IS teacher ke subject(s) ke doubts (doosre subject wale nahi).
    Full thread + media flags ke saath."""
    tp = _teacher_directory_scope(current_user, db)   # auth guard
    return _student_chat_payload(db, student_id, teacher=tp)


@router.get("/doubts-assign-targets")
def doubt_assign_targets(db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    """v93: assign dropdown — saare active teachers (khud ko chhod kar) + Admin option."""
    from models import User
    tp = _teacher_directory_scope(current_user, db)
    rows = (db.query(TeacherProfile.id,TeacherProfile.subjects,User.name)
            .join(User, TeacherProfile.user_id == User.id)
            .filter(User.is_active == True, TeacherProfile.id != tp.id)
            .order_by(User.name.asc()))
    teachers = [{"id": t.id, "name": t.name or "Teacher",
                 "subjects": (t.subjects or [])} for t in rows]
    return {"teachers": teachers, "admin": True}

@router.post("/doubts/{doubt_id}/assign")
def teacher_doubt_assign(doubt_id: int, payload: dict, db: Session = Depends(get_db),
                         current_user=Depends(get_teacher)):
    """v93: doubt ko doosre teacher ya admin ko assign karo.
    Assign karne wale ki taraf se doubt resolved maana jata hai —
    ab naye owner ki responsibility hai."""
    from models import DoubtResponse
    tp = get_teacher_profile(current_user, db)
    d = (db.query(Doubt).options(defer(Doubt.image_b64), defer(Doubt.audio_b64),
                                 defer(Doubt.answer_audio_b64), defer(Doubt.answer_attach_b64))
         .filter(Doubt.id == doubt_id, Doubt.teacher_id == tp.id)
         .populate_existing().with_for_update().first())
    if not d:
        raise HTTPException(status_code=404, detail="Doubt not found")
    if d.assigned_to_admin:
        raise HTTPException(409, "This doubt is now with MVS Foundation.")
    if (d.status.value if hasattr(d.status, "value") else d.status) == "resolved":
        raise HTTPException(status_code=400, detail="This doubt is already resolved")
    target = payload.get("target")
    to_admin = (str(target).lower() == "admin")
    new_tp = None
    if not to_admin:
        try:
            new_id = int(target)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="Invalid assign target")
        new_tp = db.query(TeacherProfile).filter(TeacherProfile.id == new_id).first()
        if not new_tp or new_tp.id == tp.id:
            raise HTTPException(status_code=400, detail="Invalid teacher selected")
    target_name = "MVS Foundation (Admin)" if to_admin else (new_tp.user.name if new_tp.user else "Teacher")
    d.assigned_by_teacher_id = tp.id
    d.assigned_by_name = current_user.name
    d.assigned_at = datetime.now()
    if to_admin:
        d.assigned_to_admin = True
    else:
        d.teacher_id = new_tp.id
        d.assigned_to_admin = False
    db.add(DoubtResponse(doubt_id=d.id, role="teacher", author_name=current_user.name,
                         author_teacher_id=tp.id,
                         body=f"Reassigned this doubt to {target_name}. They will take it forward from here."))
    # student ko batao ki unka doubt ab kiske paas hai
    if d.student and d.student.user:
        notify(db, d.student.user.id, "🔀 Your Doubt Has Been Reassigned",
               f"Your {d.subject or ''} doubt is now with {target_name} — you will get the answer from them.", "doubt", ref=d.id)
    # naye owner ko notify — Doubts section wale admins ko (full + sub-admins jinhe 'doubts' allowed).
    # Defensive: agar admin_routes purana ho (helper na ho) to crash na ho — sabhi admins ko bhej do.
    if to_admin:
        from models import User
        try:
            from admin_routes import admins_for_section as _afs
            _adm = _afs(db, "doubts")
        except Exception:
            _adm = db.query(User).filter(User.is_active == True, User.role == "admin").all()
        for au in _adm:
            notify(db, au.id, "📥 Doubt Assigned to Admin",
                   f"{current_user.name} assigned a {d.subject or ''} doubt by "
                   f"{d.student.user.name if d.student and d.student.user else 'a student'} to MVS Foundation. "
                   f"Please reply from the Doubts page.", "doubt", ref=d.id)
    elif new_tp.user:
        notify(db, new_tp.user.id, "📥 Doubt Reassigned to You",
               f"{current_user.name} assigned a {d.subject or ''} doubt by "
               f"{d.student.user.name if d.student and d.student.user else 'a student'} to you. "
               f"It is now your responsibility to resolve it.", "new_doubt", ref=d.id)
    db.commit()
    return {"message": f"Doubt assigned to {target_name}", "assigned_to": target_name}

def _t_doubt_media(b64, mime, name):
    return __import__("r2_storage").proxy_response(b64, mime or "application/octet-stream", (name or "file").replace(chr(34), ""), False, sniff=True)

def _t_own_doubt(did, db, current_user):
    tp = get_teacher_profile(current_user, db)
    d = db.query(Doubt).filter(Doubt.id == did, Doubt.teacher_id == tp.id).first()
    if not d:
        raise HTTPException(status_code=404, detail="Doubt not found")
    return d

@router.get("/doubt/{did}/image")
def teacher_doubt_image(did: int, db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    d = _t_own_doubt(did, db, current_user)
    return _t_doubt_media(d.image_b64, d.attach_mime or "image/jpeg", d.attach_name)

@router.get("/doubt/{did}/voice")
def teacher_doubt_voice(did: int, db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    d = _t_own_doubt(did, db, current_user)
    return _t_doubt_media(d.audio_b64, "audio/webm", "voice.webm")

@router.get("/doubt-response/{rid}/attach")
def teacher_doubt_resp_attach(rid: int, db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    from models import DoubtResponse
    r = db.query(DoubtResponse).get(rid)
    if not r or not getattr(r, "attach_key", None):
        raise HTTPException(status_code=404, detail="Not found")
    return _t_doubt_media(r.attach_key, r.attach_mime or "image/jpeg", r.attach_name or "attachment")

@router.get("/doubt/{did}/answer-voice")
def teacher_doubt_answer_voice(did: int, db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    d = _t_own_doubt(did, db, current_user)
    return _t_doubt_media(d.answer_audio_b64, "audio/webm", "answer.webm")

@router.get("/doubt/{did}/answer-file")
def teacher_doubt_answer_file(did: int, db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    d = _t_own_doubt(did, db, current_user)
    return _t_doubt_media(d.answer_attach_b64, d.answer_attach_mime, d.answer_attach_name)


@router.delete("/doubt/{did}/answer")
def teacher_delete_doubt_answer(did: int, db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    """Teacher apna diya hua response delete kar sakta hai — doubt wapas
    pending ho jata hai (student ko fir se jawab mil sakta hai)."""
    d = _t_own_doubt(did, db, current_user)
    d.answer = None
    d.answer_image_link = None
    d.answer_audio_b64 = None
    d.answer_attach_b64 = None
    d.answer_attach_mime = None
    d.status = DoubtStatus.pending
    d.resolved_at = None
    d.sla_snapshot = None   # re-resolve par fresh SLA snapshot lega
    db.commit()
    return {"message": "Response deleted — the doubt is pending again"}

@router.patch("/doubts/{doubt_id}/resolve")
def resolve_doubt(
    doubt_id: int,
    req: DoubtResolve,
    db: Session = Depends(get_db),
    current_user=Depends(get_teacher)
):
    from datetime import timezone
    import doubt_metrics as dm
    answer = req.answer.strip()
    link = (req.answer_image_link or "").strip() or None
    if not (answer or link or req.answer_audio_b64 or req.answer_attach_b64):
        raise HTTPException(400, "Write an answer or attach a file or recording.")
    if len(answer.encode("utf-8")) > 65535 or (link and len(link) > 500):
        raise HTTPException(400, "Please shorten your answer or link.")
    audio = attachment = mime = name = None
    if req.answer_audio_b64 or req.answer_attach_b64:
        _reply_target(db, doubt_id, current_user.id, resolve=True, preflight=True)
        if req.answer_audio_b64:
            audio = _reply_upload(req.answer_audio_b64, "doubt-audio", "audio/webm")
        if req.answer_attach_b64:
            mime, name = _reply_file_meta(req.answer_attach_mime, req.answer_attach_name)
            attachment = _reply_upload(req.answer_attach_b64, "doubt-attach", mime)

    d = _reply_target(db, doubt_id, current_user.id, resolve=True)
    replay = d.status == DoubtStatus.resolved
    if replay:
        # An unchanged text-only retry is safe. Never overwrite an existing
        # answer, or assume that two similarly named files are identical.
        if (not answer or audio or attachment or link or d.answer_image_link or d.answer != answer
                or db.query(Doubt.id).filter(Doubt.id == d.id,
                    (func.length(Doubt.answer_audio_b64) > 0) |
                    (func.length(Doubt.answer_attach_b64) > 0)).with_for_update().first()):
            raise HTTPException(409, "This doubt already has an answer. Review it before sending again.")
    else:
        d.answer = answer
        d.answer_image_link = link
        d.answer_audio_b64 = audio
        d.answer_attach_b64 = attachment
        d.answer_attach_mime = mime
        d.answer_attach_name = name
        d.status = DoubtStatus.resolved
        d.resolved_at = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)
        d.sla_snapshot = dm.sla_hours(db)
        _notify_doubt_student(db, d, "Your Doubt Is Resolved! ✅",
                              f"{d.subject} — {(d.topic or '')[:300]}: {current_user.name} has replied.",
                              "doubt_resolved")
    metrics = dm.metrics_for(d.created_at, d.resolved_at, d.sla_snapshot,
                             d.sla_snapshot or dm.sla_hours(db), dm.office_cfg(db))
    receipt = {"message": "Doubt resolved! The student has been notified.",
               "status": "resolved", "replayed": replay,
               "resolved_at": ist_iso(d.resolved_at), "resolve_metrics": metrics}
    db.commit()
    return receipt


# ===== NOTIFICATIONS =====
@router.get("/notifications")
def get_notifications(db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    notifs = db.query(Notification).filter(
        Notification.user_id == current_user.id
    ).order_by(Notification.created_at.desc()).limit(20).all()
    try:
        from models import _notif_clean
        for n in notifs:
            try:
                ct = _notif_clean(n.title); cm = _notif_clean(n.message)
                if ct != n.title:
                    n.title = ct
                if cm != n.message:
                    n.message = cm
                db.expunge(n)
            except Exception:
                pass
    except Exception:
        pass
    return notifs

@router.patch("/notifications/read-all")
def mark_all_read(db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    """Panel/bell view karte hi sab notifications ek saath read — badge/blink clear."""
    db.query(Notification).filter(Notification.user_id == current_user.id,
                                  Notification.is_read == False).update(
        {"is_read": True, "read_at": datetime.now()}, synchronize_session=False)
    db.commit()
    return {"ok": True}


@router.patch("/notifications/{notif_id}/read")
def mark_read(notif_id: int, db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    n = db.query(Notification).filter(Notification.id == notif_id, Notification.user_id == current_user.id).first()
    if n:
        n.is_read = True
        if not n.read_at:
            n.read_at = datetime.now()
        db.commit()
    return {"message": "Marked as read"}


@router.patch("/notifications/{notif_id}/click")
def mark_notif_clicked(notif_id: int, db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    """Record the first link open for this recipient. Reads are tracked separately."""
    db.query(Notification).filter(
        Notification.id == notif_id,
        Notification.user_id == current_user.id,
        Notification.clicked_at.is_(None)
    ).update({"clicked_at": datetime.utcnow()}, synchronize_session=False)
    db.commit()
    return {"ok": True}


# ===== TIMETABLE ENTRIES (chapter + parts + date + day) =====
try:
    import subjects_registry as _SR
except Exception:
    _SR = None

def _subj_norm(s):
    """Subject matching key — NIOS canonical registry se (case/alias/code/prefix
    sab handle). 'PHYSICS'=='Physics', 'SCIENCE'=='Science and Technology',
    'Data Entry Op (229)'=='Data Entry Operations'."""
    if _SR is not None:
        try:
            return _SR.canon_norm(s)
        except Exception:
            pass
    import re as _re
    s = str(s or "")
    s = _re.sub(r"\s*[\(\[][^\)\]]*\d+[^\)\]]*[\)\]]\s*$", "", s)
    s = _re.sub(r"\s*[-–—_/]\s*\d{2,}\s*$", "", s)
    s = _re.sub(r"\s+", " ", s).strip().lower()
    s = _re.sub(r"\bop\b", "operations", s)
    return re.sub(r"[^a-z0-9]", "", s)

def _subj_canon(s):
    """Display ke liye official naam (registry se; fallback cleaned input)."""
    if _SR is not None:
        try:
            return _SR.canon_display(s)
        except Exception:
            pass
    return s

def _subj_eq(a, b):
    na, nb = _subj_norm(a), _subj_norm(b)
    return bool(na) and na == nb


def _tt_entry_key(subject, cls):
    """Class-AWARE identity key (canon code+class). Isse Economics 10 aur
    Economics 12 kabhi ek nahi maane jaate."""
    if _SR is not None:
        try:
            return _SR.canon_key(subject, cls)
        except Exception:
            pass
    import re as _re
    c = _re.sub(r"[^0-9]", "", str(cls or ""))
    return _subj_norm(subject) + "|" + c


def _teacher_classkeys(tp):
    """(class-aware keys ka set, subject_classes hai ya nahi). subject_classes se
    banta hai (subject+class dono). Na ho to legacy — caller class filter skip kare."""
    keys = set()
    for sc in (getattr(tp, "subject_classes", None) or []):
        try:
            nm = (sc.get("subject") or "").strip()
            cl = str(sc.get("class") or "").strip()
        except Exception:
            continue
        if nm:
            keys.add(_tt_entry_key(nm, cl))
    return keys, bool(keys)

def _teacher_subj_class_map(tp):
    """{subject_norm: set(class_digits)} teacher ke subject_classes se. Empty -> None (legacy
    teacher jisne class set nahi ki -> caller class filter skip kare, koi regression na ho).
    Isse dual-class subject (English/Hindi/DEO) ke Class 10 vs 12 ka material/content alag rehta."""
    import re as _re
    m = {}
    for sc in (getattr(tp, "subject_classes", None) or []):
        try:
            nm = _subj_norm(sc.get("subject") or "")
            cl = _re.sub(r"[^0-9]", "", str(sc.get("class") or ""))
        except Exception:
            continue
        if nm and cl:
            m.setdefault(nm, set()).add(cl)
    return m or None

def _class_filter(tp, entries):
    """Teacher ke timetable entries ko unki ASSIGNED class(es) tak scope karo — EK hi jagah se,
    taaki har section me behaviour same rahe. Isse dual-class subjects (English/Hindi/DEO —
    Class 10 vs Class 12) KABHI merge nahi hote: Class 12 teacher ko sirf Class 12, Class 10
    teacher ko sirf Class 10 dikhe. subject_classes set na ho (legacy teacher) to filter skip
    (behaviour pehle jaisa). Self-owned (teacher_id), crash 'Day N', aur bina class_name wali
    entries hamesha rakhte hain (yahi /my-timetable wali proven logic)."""
    _ck, _has = _teacher_classkeys(tp)
    if not _has:
        return list(entries)
    import re as _re
    out = []
    for e in entries:
        if getattr(e, "teacher_id", None) == tp.id:
            out.append(e); continue
        _p = (getattr(e, "part", "") or "").strip()
        if _p and _re.match(r"^day\s*\d+$", _p, _re.I):
            out.append(e); continue
        if not str(getattr(e, "class_name", "") or "").strip():
            out.append(e); continue
        if _tt_entry_key(getattr(e, "subject", ""), getattr(e, "class_name", "")) in _ck:
            out.append(e)
    return out

def _subj_scope_for(db, model, subjects, *constraints):
    """Assigned subjects + DB me stored unke variants (e.g. 'X (229)') ka map:
    {stored_subject: canonical_assigned_subject}. Exact naam ho to wahi."""
    scope, norm = {}, {}
    for s in subjects or []:
        n = _subj_norm(s)
        if n:
            norm[n] = _subj_canon(s)
            scope[s] = _subj_canon(s)
    if not norm:
        return scope
    try:
        for (v,) in db.query(model.subject).filter(*constraints).distinct().all():
            if v and v not in scope and _subj_norm(v) in norm:
                scope[v] = norm[_subj_norm(v)]
    except Exception:
        pass
    return scope

def _subj_class_digits(db, subject, *, admin_classes=None):
    """Subject ka official class '10'/'12' — admin ke AvailableSubject se pehle,
    phir NIOS registry fallback. Subject DONO classes me ho (English/Hindi/DEO)
    ya pata na chale -> None (tab caller jo class di hai use rakhe).
    v123: isi se 'Social Science (Class 12)' jaisi phantom splitting rukti hai —
    Social Science 10th-only subject hai, uska material kabhi 12 tag nahi hoga."""
    norm = _subj_norm(subject)
    if not norm:
        return None
    classes = set()
    if admin_classes is not None:
        classes = admin_classes.get(norm, set())
    else:
        try:
            from models import AvailableSubject
            for r in db.query(AvailableSubject).filter(AvailableSubject.is_active == True).all():
                if _subj_norm(r.name) == norm:
                    c = str(r.class_level or "").strip()
                    if c in ("10", "12"):
                        classes.add(c)
        except Exception:
            pass
    if len(classes) == 1:
        return next(iter(classes))
    if len(classes) > 1:
        return None                      # admin ne dono classes me rakha hai — dual-class
    if _SR is not None:
        try:
            in10 = _SR.canon_subject(subject, "10")
            in12 = _SR.canon_subject(subject, "12")
            if in10 and not in12:
                return "10"
            if in12 and not in10:
                return "12"
        except Exception:
            pass
    return None


def _serialize_tt(e, canon=None):
    return {
        "id": e.id, "subject": canon or e.subject, "class_name": e.class_name,
        "chapter": e.chapter, "part": e.part,
        "date": str(e.entry_date) if e.entry_date else None, "day": e.day,
        "time": clock_display(getattr(e, "time_text", None)), "type": getattr(e, "entry_type", None) or "chapter", "status": getattr(e, "status", None) or "approved",
        "completed": bool(getattr(e, "completed", False)),
        "topic_covered": getattr(e, "topic_covered", None),
        "homework": getattr(e, "homework", None),
        "dpp_given": bool(getattr(e, "dpp_given", False)),
        "remarks": getattr(e, "remarks", None),
        "start_time": clock_display(getattr(e, "start_time", None)),
        "end_time": clock_display(getattr(e, "end_time", None)),
        "resched_by": getattr(e, "resched_by", None),
        "batch_id": getattr(e, "batch_id", None),
        "mirror_of_id": getattr(e, "mirror_of_id", None),
        "youtube_link": getattr(e, "youtube_link", None) or "",
        "linked_test_id": getattr(e, "linked_test_id", None),
        "completed_at": str(getattr(e, "completed_at", "")) if getattr(e, "completed_at", None) else None
    }

@router.post("/timetable-entry")
def add_tt_entry(payload: dict, db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    tp = get_teacher_profile(current_user, db)
    from models import TimetableEntry
    edate = None
    d = (payload.get("entry_date") or "").strip()
    if d:
        try:
            edate = datetime.strptime(d, "%Y-%m-%d").date()
        except Exception:
            edate = None
    bids = (_et14_create_batches(db, tp, "add", payload, [edate]) if "batch_selection" in payload
            else [_tt_batch_id(payload.get("batch_id") or 0)])
    _guard_live_targets(db, tp, bids)
    entries = [TimetableEntry(
        teacher_id=tp.id,
        subject=(payload.get("subject") or "").strip(),
        class_name=(payload.get("class_name") or "").strip(),
        chapter=(payload.get("chapter") or "").strip(),
        part=(payload.get("part") or "").strip() or None,
        entry_date=edate,
        day=(payload.get("day") or "").strip() or None,
        time_text=clock_input(payload.get("time"), True, True) or None,
        entry_type=(payload.get("type") or "chapter").strip(),
        batch_id=bid
    ) for bid in bids]
    db.add_all(entries)
    db.commit()
    return dict(_serialize_tt(entries[0]), added=len(entries))


@router.get("/timetable-entries")
def list_tt_entries(db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    tp = get_teacher_profile(current_user, db)
    from models import TimetableEntry
    es = db.query(TimetableEntry).filter(TimetableEntry.teacher_id == tp.id,
        TimetableEntry.archive_gen_id.is_(None)).order_by(
        TimetableEntry.subject, TimetableEntry.chapter, TimetableEntry.entry_date
    ).all()
    return [_serialize_tt(e) for e in es]

def _tt_batch_label(e, bmap):
    """Ek timetable entry kis BATCH ki hai uska readable naam — batch name, warna class, warna Global."""
    try:
        return (bmap.get(getattr(e, "batch_id", None)) or (getattr(e, "class_name", "") or "").strip() or "Global")
    except Exception:
        return "Global"


def _can_delete_schedule(tp, entry):
    """Allow own published rows and Admin imports in the assigned class, never a colleague's rows."""
    if not entry or entry.archive_gen_id is not None or entry.status == "pending":
        return False
    if entry.teacher_id is not None:
        return entry.teacher_id == tp.id
    if not any(_subj_eq(entry.subject, name) for name in tp.subjects or []):
        return False
    keys, assigned = _teacher_classkeys(tp)
    return (not assigned or not str(entry.class_name or "").strip()
            or _tt_entry_key(entry.subject, entry.class_name) in keys)


@router.get("/timetable-entry/{entry_id}/batches")
def tt_entry_batches(entry_id: int, db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    """Preview only this entry. A shared report never grants a bulk delete."""
    tp = get_teacher_profile(current_user, db)
    from models import TimetableEntry, Batch
    e = db.query(TimetableEntry).filter(TimetableEntry.id == entry_id).first()
    if not _can_delete_schedule(tp, e):
        raise HTTPException(status_code=404, detail="Entry not found")
    name = db.query(Batch.name).filter(Batch.id == e.batch_id).scalar() if e.batch_id else None
    item = {"id": e.id, "batch_id": e.batch_id, "batch": _tt_batch_label(e, {e.batch_id: name}),
            "completed": bool(e.completed), "is_this": True}
    return {"id": e.id, "part": e.part or "", "chapter": e.chapter or "",
            "subject": e.subject or "", "date": str(e.entry_date) if e.entry_date else "",
            "time": clock_display(e.time_text) or "", "count": 1, "batches": [item]}


@router.delete("/timetable-entry/{entry_id}")
def delete_tt_entry(entry_id: int, scope: str = "one", db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    """Delete this entry only, including when the same lesson exists in other batches."""
    tp = get_teacher_profile(current_user, db)
    from models import TimetableEntry, Batch
    if scope != "one":
        raise HTTPException(400, "Refresh your timetable and choose a single batch entry.")
    e = db.query(TimetableEntry).filter(TimetableEntry.id == entry_id).with_for_update().first()
    if not _can_delete_schedule(tp, e):
        raise HTTPException(status_code=404, detail="Entry not found")
    name = db.query(Batch.name).filter(Batch.id == e.batch_id).scalar() if e.batch_id else None
    label = _tt_batch_label(e, {e.batch_id: name})
    detail = ("Deleted part '%s'" % e.part) if e.part else "Deleted class"
    if e.entry_date:
        detail += " (%s)" % e.entry_date.strftime("%d %b")
    db.delete(e)
    db.commit()
    _log_activity(db, tp, "class_delete", e.subject, e.chapter, detail)
    return {"message": "Class deleted", "deleted": 1, "batches": [label]}


@router.delete("/timetable-entries/all")
def clear_tt_entries(db: Session = Depends(get_db), current_user=Depends(get_teacher),
                     batch_id: Optional[int] = None):
    tp = get_teacher_profile(current_user, db)
    from models import TimetableEntry
    db.query(TimetableEntry).filter(
        TimetableEntry.teacher_id == tp.id, TimetableEntry.archive_gen_id.is_(None),
        TimetableEntry.batch_id == _tt_batch_id(batch_id),
        func.coalesce(TimetableEntry.status, "") != "pending").delete(synchronize_session=False)
    db.commit()
    return {"message": "Batch timetable cleared"}


@router.post("/timetable-pdf")
async def upload_timetable_pdf(
    file: UploadFile = File(...),
    class_name: str = Form("Class 12"),
    subject: str = Form(""),
    replace: str = Form("false"),
    preview: str = Form("false"),
    db: Session = Depends(get_db),
    current_user=Depends(get_teacher),
    batch_id: Optional[int] = Form(None)
):
    tp = get_teacher_profile(current_user, db)
    from models import TimetableEntry
    import tt_parser
    raw = await file.read()
    try:
        rows = tt_parser.parse_pdf(raw, force_subject=(subject.strip() or None))
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"PDF parse error: {e}")
    if not rows:
        raise HTTPException(status_code=400, detail="No valid row found in the PDF. A text-based PDF is required.")

    subjects_found = sorted(set(r["subject"] for r in rows))
    # preview mode: sirf parsed rows dikhao, DB me kuch save mat karo
    if preview.lower() == "true":
        try:
            import syllabus_routes
            rows = syllabus_routes.annotate_timetable_rows(db, class_name, rows)
        except Exception:
            pass
        return {"added": 0, "subjects": subjects_found, "preview": rows}
    # replace sirf SAME CLASS ki entries hatao — dusri class ka same-name subject alag timetable hai
    return teacher_timetable_pdf_commit({"rows": rows, "class_name": class_name,
        "replace": replace, "batch_id": batch_id}, db=db, current_user=current_user)


@router.post("/timetable-pdf-commit")
def teacher_timetable_pdf_commit(payload: dict, db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    tp = get_teacher_profile(current_user, db)
    from models import TimetableEntry
    rows = payload.get("rows") or []
    class_name = (payload.get("class_name") or "Class 12").strip()
    replace = str(payload.get("replace") or "false")
    # batch-scoped commit: batch_id>0 -> us batch ka timetable; 0/blank -> global (batch_id NULL)
    _bid = _tt_batch_id(0 if payload.get("batch_id") == "" else payload.get("batch_id"))
    clean = []
    for r in rows:
        sub = (r.get("subject") or "").strip()
        ch = (r.get("chapter") or "").strip()
        if not sub or not ch:
            continue
        # per-row class (Excel round-trip me preserve) -> warna upload ka chuna hua class
        rc = (r.get("class_name") or "").strip() or class_name
        clean.append({"subject": sub, "chapter": ch, "part": (r.get("part") or "").strip() or None,
                      "date": r.get("date") or "", "day": (r.get("day") or "").strip(),
                      "time": clock_input(r.get("time"), True, True), "type": r.get("type") or "chapter",
                      "class_name": rc})
    if not clean:
        raise HTTPException(status_code=400, detail="No valid rows left — keep at least 1 chapter.")
    subjects_found = sorted(set(r["subject"] for r in clean))
    targets = [_bid]
    if "batch_selection" in payload:
        if replace.lower() == "true":
            raise HTTPException(400, "Replace is available for a single batch only.")
        for row in clean:
            try:
                row["parsed_date"] = datetime.strptime(row["date"], "%Y-%m-%d").date() if row["date"] else None
            except (TypeError, ValueError):
                raise HTTPException(400, "Check the dates in the timetable before importing.")
        targets = _et14_create_batches(db, tp, "import", dict(payload, subjects=clean),
                                       [r["parsed_date"] for r in clean])
    _guard_live_targets(db, tp, targets)
    if replace.lower() == "true":
        from sqlalchemy import tuple_
        # Match exact subject/class pairs, avoiding cross-products on mixed Excel imports.
        pairs = {(r["subject"], r["class_name"]) for r in clean}
        t = TimetableEntry
        db.query(t).filter(t.teacher_id == tp.id, t.archive_gen_id.is_(None),
            t.batch_id == _bid, tuple_(t.subject, t.class_name).in_(pairs)).delete(synchronize_session=False)
    added = 0
    for r in clean:
        edate = None
        try: edate = datetime.strptime(r["date"], "%Y-%m-%d").date()
        except Exception: pass
        for target in targets:
            db.add(TimetableEntry(
                teacher_id=tp.id, subject=r["subject"], class_name=r["class_name"],
                chapter=r["chapter"], part=r["part"], entry_date=edate,
                day=r["day"] or None, time_text=r["time"] or None, entry_type=r["type"],
                batch_id=target
            ))
            added += 1
    db.commit()
    return {"added": added, "subjects": subjects_found, "batch_id": _bid, "batches": len(targets)}


# ===== TT-2: TIMETABLE EXPORT (download) + EXCEL RE-UPLOAD (batch-wise) =====
def _tt_export_rows(db, tp, batch):
    """Teacher ke timetable entries (subject-scope, pending chhod ke), optional batch filter.
    batch: int=us batch ka; 'global'/'-1'=global (batch_id NULL); ''/None/'all'=sab."""
    from models import TimetableEntry
    from sqlalchemy import or_
    subs = tp.subjects or []
    scope = _subj_scope_for(db, TimetableEntry, subs)
    q = db.query(TimetableEntry).filter(_schedule_filter(tp, scope))
    _b = str(batch or "").strip().lower()
    if _b in ("global", "-1"):
        q = q.filter(TimetableEntry.batch_id.is_(None))
    elif _b and _b != "all":
        try:
            q = q.filter(TimetableEntry.batch_id == int(_b))
        except Exception:
            pass
    es = q.order_by(TimetableEntry.subject, TimetableEntry.class_name, TimetableEntry.entry_date).all()
    return _schedule_rows(db, tp, es)


def _col_letter(i):
    """0-based column index -> A, B, ... Z, AA ..."""
    s = ""
    i += 1
    while i > 0:
        i, rem = divmod(i - 1, 26)
        s = chr(65 + rem) + s
    return s


def _col_index(letters):
    """'A'->0, 'B'->1, 'AA'->26 ..."""
    n = 0
    for ch in letters:
        n = n * 26 + (ord(ch) - 64)
    return n - 1


def _xlsx_bytes(headers, rows, sheet_name="Timetable"):
    """Build a minimal, valid .xlsx using ONLY the Python standard library (zipfile + XML).
    Koi external package (openpyxl) ki zaroorat nahi -> server pe hamesha chalta hai. Saari cells
    inline-string ke roop me (date bhi text) taaki teacher sirf date badal ke wapas upload kar sake."""
    import io, zipfile

    def _esc(s):
        s = "" if s is None else str(s)
        return (s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
                 .replace('"', "&quot;"))

    def _cell(col, r, val):
        return ('<c r="%s%d" t="inlineStr"><is><t xml:space="preserve">%s</t></is></c>'
                % (col, r, _esc(val)))

    all_rows = [list(headers)] + [list(x) for x in rows]
    body = []
    for ri, row in enumerate(all_rows, start=1):
        cells = "".join(_cell(_col_letter(ci), ri, v) for ci, v in enumerate(row))
        body.append('<row r="%d">%s</row>' % (ri, cells))
    sheet_xml = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                 '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                 '<sheetData>' + "".join(body) + '</sheetData></worksheet>')
    content_types = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                     '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                     '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                     '<Default Extension="xml" ContentType="application/xml"/>'
                     '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
                     '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
                     '</Types>')
    root_rels = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                 '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                 '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
                 '</Relationships>')
    workbook = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
                'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
                '<sheets><sheet name="%s" sheetId="1" r:id="rId1"/></sheets></workbook>' % _esc(sheet_name))
    wb_rels = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
               '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
               '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
               '</Relationships>')
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", content_types)
        z.writestr("_rels/.rels", root_rels)
        z.writestr("xl/workbook.xml", workbook)
        z.writestr("xl/_rels/workbook.xml.rels", wb_rels)
        z.writestr("xl/worksheets/sheet1.xml", sheet_xml)
    return buf.getvalue()


def _read_xlsx_grid(raw):
    """Read an .xlsx into a list-of-rows (each row a list of string cells) using ONLY stdlib.
    Handles sharedStrings (t='s'), inline strings (t='inlineStr'), 'str', and plain numbers —
    so files re-saved by Excel bhi theek parse hote hain."""
    import io, zipfile, re
    from xml.etree import ElementTree as ET
    NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    z = zipfile.ZipFile(io.BytesIO(raw))
    names = z.namelist()
    # shared strings (optional)
    shared = []
    if "xl/sharedStrings.xml" in names:
        try:
            sroot = ET.fromstring(z.read("xl/sharedStrings.xml"))
            for si in sroot.findall(NS + "si"):
                shared.append("".join((t.text or "") for t in si.iter(NS + "t")))
        except Exception:
            shared = []
    # first worksheet
    sheet = None
    for n in sorted(x for x in names if x.startswith("xl/worksheets/") and x.endswith(".xml")):
        sheet = n
        break
    if not sheet:
        return []
    root = ET.fromstring(z.read(sheet))
    grid = []
    for row in root.iter(NS + "row"):
        cells = {}
        maxc = -1
        auto = 0
        for c in row.findall(NS + "c"):
            ref = c.get("r") or ""
            m = re.match(r"([A-Z]+)", ref)
            ci = _col_index(m.group(1)) if m else auto
            auto = ci + 1
            t = c.get("t")
            v = c.find(NS + "v")
            isn = c.find(NS + "is")
            val = ""
            if t == "s" and v is not None and v.text is not None:
                try:
                    val = shared[int(v.text)]
                except Exception:
                    val = ""
            elif t == "inlineStr" and isn is not None:
                val = "".join((tt.text or "") for tt in isn.iter(NS + "t"))
            elif v is not None:
                val = v.text or ""
            cells[ci] = val
            if ci > maxc:
                maxc = ci
        grid.append([cells.get(i, "") for i in range(maxc + 1)])
    return grid


def _parse_timetable_xlsx(raw, filename=""):
    """Excel (.xlsx) ya CSV timetable ko rows me parse karo (PDF-preview jaisa shape), sirf stdlib se.
    Header naam se column match (case-insensitive): Subject, Class, Chapter, Part, Date, Day, Time, Type.
    Date kisi bhi format me ho -> YYYY-MM-DD (Excel serial-number date bhi handle). Day date se auto."""
    from datetime import datetime as _dt, timedelta as _td
    import csv, io
    import tt_parser
    DAYS = ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday']
    fn = (filename or "").lower()
    is_csv = fn.endswith(".csv") or (raw[:4] not in (b"PK\x03\x04",) and b"," in raw[:400] and b"PK" != raw[:2])
    if is_csv:
        try:
            text = raw.decode("utf-8-sig")
        except Exception:
            text = raw.decode("latin-1", "ignore")
        grid = [list(r) for r in csv.reader(io.StringIO(text))]
    else:
        grid = _read_xlsx_grid(raw)

    def _norm(h):
        return str(h or "").strip().lower()

    header = None
    out = []
    for cells in grid:
        if cells is None:
            continue
        if header is None:
            low = [_norm(c) for c in cells]
            if any(x in ("subject", "chapter", "topic") for x in low):
                header = {}
                for i, c in enumerate(low):
                    if c == "subject": header["subject"] = i
                    elif c in ("class", "class_name", "class name"): header["class_name"] = i
                    elif c in ("chapter", "topic"): header["chapter"] = i
                    elif c in ("part", "topic/part", "part/topic"): header["part"] = i
                    elif c == "date": header["date"] = i
                    elif c == "day": header["day"] = i
                    elif c in ("time", "slot"): header["time"] = i
                    elif c in ("type", "entry_type"): header["type"] = i
            continue

        def _get(k):
            i = header.get(k)
            if i is None or i >= len(cells):
                return ""
            return cells[i]

        subject = str(_get("subject") or "").strip()
        chapter = str(_get("chapter") or "").strip()
        if not subject and not chapter:
            continue
        dval = str(_get("date") or "").strip()
        dstr = ""
        if dval:
            # Excel serial-number date (e.g. 46500) -> real date
            if dval.replace(".", "", 1).isdigit() and 20000 <= float(dval) <= 80000:
                try:
                    dstr = (_dt(1899, 12, 30) + _td(days=int(float(dval)))).strftime("%Y-%m-%d")
                except Exception:
                    dstr = ""
            if not dstr:
                dd = tt_parser.parse_date(dval)
                if dd:
                    dstr = dd.strftime("%Y-%m-%d")
        day = str(_get("day") or "").strip()
        if dstr:
            try:
                day = DAYS[_dt.strptime(dstr, "%Y-%m-%d").weekday()]
            except Exception:
                pass
        out.append({
            "subject": subject,
            "class_name": str(_get("class_name") or "").strip(),
            "chapter": chapter,
            "part": str(_get("part") or "").strip(),
            "date": dstr,
            "day": day,
            "time": clock_excel(_get("time")),
            "type": (str(_get("type") or "").strip() or "chapter"),
        })
    return out


@router.get("/timetable-export")
def teacher_timetable_export(batch: str = "", db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    """Maujooda timetable ko Excel (.xlsx) me download karo — teacher sirf DATE badal ke
    kisi bhi batch ke liye wapas upload kar sakta hai (formatting same rehti hai). stdlib-only,
    server pe koi dependency nahi."""
    from fastapi import Response
    tp = get_teacher_profile(current_user, db)
    es = _tt_export_rows(db, tp, batch)
    headers = ["Subject", "Class", "Chapter", "Part", "Date", "Day", "Time", "Type"]
    rows = []
    for e in es:
        rows.append([
            e.subject or "", e.class_name or "", e.chapter or "", e.part or "",
            (e.entry_date.strftime("%Y-%m-%d") if e.entry_date else ""),
            e.day or "", clock_display(getattr(e, "time_text", None)) or "",
            getattr(e, "entry_type", None) or "chapter",
        ])
    data = _xlsx_bytes(headers, rows)
    return Response(content=data,
                    media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": 'attachment; filename="MVS_Timetable.xlsx"'})


@router.post("/timetable-xlsx")
async def upload_timetable_xlsx(
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    current_user=Depends(get_teacher)
):
    """Excel/CSV timetable upload -> parse -> preview rows (PDF jaisa flow). Save commit se hota hai."""
    get_teacher_profile(current_user, db)
    raw = await file.read()
    try:
        rows = _parse_timetable_xlsx(raw, getattr(file, "filename", "") or "")
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Excel parse error: {e}")
    if not rows:
        raise HTTPException(status_code=400, detail="No valid rows found. Use the downloaded Excel and keep the column headers.")
    subjects_found = sorted(set(r["subject"] for r in rows if r.get("subject")))
    return {"added": 0, "subjects": subjects_found, "preview": rows}

def _report_group_siblings(db, e, *, strict=False):
    """Narrow candidates for report publication only. Schedule edits never use this."""
    from models import TimetableEntry as T
    if not (e and e.batch_id and e.entry_date and (e.time_text or "").strip() and e.subject):
        return []
    try:
        siblings = (db.query(T).options(defer(T.shift_plan)).filter(
            T.id != e.id, T.teacher_id == e.teacher_id, T.subject == e.subject,
            T.entry_date == e.entry_date,
            T.entry_type.in_(("chapter", "lecture")), T.batch_id != e.batch_id,
            T.archive_gen_id.is_(None)).order_by(T.id).with_for_update().all())
        return _tt_running(db, [s for s in siblings if clock_display(s.time_text) == clock_display(e.time_text)])
    except Exception:
        if strict:
            raise
        return []


def _same_report_lesson(primary, other, *, previous_chapter=None):
    """Only live, matching batch copies of the lesson. A shared time alone
    cannot link a test, another teacher's slot or a different chapter/part."""
    def active(e):
        return (e.archive_gen_id is None and e.status in (None, "", "approved")
                and e.entry_type in ("chapter", "lecture") and not e.linked_test_id
                and not _tt_is_test_entry(e))
    def key(e):
        # A crash report can fill an empty scheduled chapter. Compare the two
        # schedules *before* the report so another batch's edit is never overwritten.
        chapter = previous_chapter if e is primary and previous_chapter is not None else e.chapter
        return tuple((x or "").strip().casefold() for x in
                     (e.subject, chapter, e.part, clock_display(e.time_text)))
    return bool(primary and other and primary.entry_date and (primary.time_text or "").strip()
                and (primary.chapter or "").strip() and active(primary) and active(other)
                and primary.teacher_id == other.teacher_id and primary.entry_date == other.entry_date
                and primary.batch_id is not None and primary.batch_id != other.batch_id and other.batch_id is not None
                and (primary.class_name == other.class_name or not
                     re.fullmatch(r"day\s*\d+", (primary.part or "").strip(), re.I))
                and key(primary) == key(other))


def _group_propagate_completion(db, primary, payload, *, staged=False, profile=None, previous_chapter=None, selected=None):
    """Primary class ki report ko same-time sister batches me copy karo + unhe MIRROR mark karo.
    Mirror entry har batch me 'completed' dikhegi (students ko notes milenge) par teacher ke
    HOURS/CLASS-COUNT me count NAHI hogi -> ek physical class ek hi baar. Returns mirror ids."""
    from models import TimetableEntry
    if not hasattr(TimetableEntry, "mirror_of_id"):
        return []
    try:
        # Explicit rows were matched and locked against the original lesson,
        # before the teacher's crash-course chapter choices changed its name.
        sibs = (selected[1:] if selected is not None
                else _report_group_siblings(db, primary, strict=staged))
        mids = []
        for s in sibs:
            if (s.completed or s.mirror_of_id or (profile and not _can_delete_schedule(profile, s))
                    or (selected is None and not _same_report_lesson(
                        primary, s, previous_chapter=previous_chapter))):
                if selected is not None:
                    raise HTTPException(409, "A selected class changed. Review the batches again.")
                continue
            if previous_chapter is not None:
                s.chapter = primary.chapter
            s.completed = True
            s.completed_at = primary.completed_at
            # topic/homework/timing/remarks = jo physically padhaya (same class). chapter (scheduled
            # syllabus position) ko NAHI chhedte -> har batch ka apna syllabus intact rehta hai.
            s.topic_covered = primary.topic_covered
            s.start_time = primary.start_time
            s.end_time = primary.end_time
            s.homework = primary.homework
            s.dpp_given = primary.dpp_given
            s.remarks = primary.remarks
            s.mirror_of_id = primary.id
            mids.append(s.id)
        if mids and not staged:
            db.commit()
        return mids
    except Exception:
        if staged:
            raise
        try:
            db.rollback()
        except Exception:
            pass
        return []


@router.patch("/timetable-entry/{entry_id}")
def edit_tt_entry(entry_id: int, payload: dict, db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    tp = get_teacher_profile(current_user, db)
    from models import TimetableEntry
    selected = "batch_selection" in payload
    if selected:
        rows = _et14_select(db, tp, entry_id, "edit", payload)
    else:
        rows = [db.query(TimetableEntry).filter(TimetableEntry.id == entry_id).with_for_update().first()]
    e = rows[0]
    if not _can_delete_schedule(tp, e):
        raise HTTPException(status_code=404, detail="Entry not found")
    _old_time = clock_display(e.time_text) or ""
    _old_date = e.entry_date.strftime("%d %b") if e.entry_date else ""
    _changed = []
    patch = {}
    for key, attr in (("part", "part"), ("time", "time_text"), ("youtube_link", "youtube_link")):
        if key in payload:
            patch[attr] = (clock_input(payload.get(key), True, True) if key == "time" else (payload.get(key) or "").strip()) or None
    chapter = (payload.get("chapter") or "").strip()
    if chapter:
        patch["chapter"] = chapter
    if (payload.get("type") or "").strip() in ("chapter", "event"):
        patch["entry_type"] = payload["type"].strip()
    if "entry_date" in payload:
        value = (payload.get("entry_date") or "").strip()
        try:
            day = datetime.strptime(value, "%Y-%m-%d").date() if value else None
        except ValueError:
            raise HTTPException(status_code=400, detail="Date must be in YYYY-MM-DD format")
        patch.update(entry_date=day, day=day.strftime("%A") if day else None)
    next_date = patch.get("entry_date", e.entry_date)
    next_time = patch.get("time_text", e.time_text)
    if _tt_is_test_entry(e):
        if e.completed or e.linked_test_id or e.mirror_of_id or (not selected and not _tt_running(db, rows)):
            raise HTTPException(409, "This test slot is no longer editable.")
        # Topic saves cannot move one or more tests around the approval flow,
        # even if the original batch is already at the proposed time.
        if any(("entry_date" in patch and next_date != row.entry_date) or
               ("time_text" in patch and clock_display(next_time) != clock_display(row.time_text))
               for row in rows):
            raise HTTPException(409, "Use Reschedule to send test timing changes for admin approval.")
    if selected and (next_date != e.entry_date or clock_display(next_time) != clock_display(e.time_text)):
        _et14_date_guard(db, [row.batch_id for row in rows], [next_date])
        if next_date and next_time:
            _et14_schedule_conflicts(db, tp, rows, next_time, next_date)
    # The crash form sends both fields. Editing only chapters must not clear
    # another batch's existing YouTube link when the source link was untouched.
    if selected and "youtube_link" in patch and patch["youtube_link"] == (e.youtube_link or None):
        patch.pop("youtube_link")
    for row in rows:
        for key, value in patch.items():
            setattr(row, key, value)
    db.commit()
    _new_time = clock_display(e.time_text) or ""
    _new_date = e.entry_date.strftime("%d %b") if e.entry_date else ""
    if _old_time != _new_time:
        _changed.append("time %s \u2192 %s" % (_old_time or "\u2014", _new_time or "\u2014"))
    if _old_date != _new_date:
        _changed.append("date %s \u2192 %s" % (_old_date or "\u2014", _new_date or "\u2014"))
    _act = "timing_change" if (_old_time != _new_time or _old_date != _new_date) else "class_edit"
    _log_activity(db, tp, _act, e.subject, e.chapter,
                  ("; ".join(_changed) or "Edited class details") + f" ({len(rows)} entries)")
    return dict(_serialize_tt(e), updated=len(rows))


def _log_activity(db, tp, action, subject="", chapter="", detail=""):
    """Teacher ke portal action ko log karo (audit + performance context)."""
    try:
        from models import TeacherActivity
        db.add(TeacherActivity(teacher_id=tp.id, action=action, subject=(subject or "")[:120],
                               chapter=(chapter or "")[:250], detail=(detail or "")[:1000]))
        db.commit()
    except Exception:
        db.rollback()

# ===== TEACHER: DELETE OWN SUBJECT TIMETABLE (one click, type-to-confirm on frontend) =====
def _tt_subject_query(db, tp, subject, batch_id, class_name):
    """Shared guard for bulk timetable operations, including the global timetable."""
    from models import TimetableEntry as t
    from sqlalchemy import or_
    if not isinstance(class_name, str):
        raise HTTPException(400, "Select a class in the timetable.")
    target = _tt_batch_id(batch_id)
    constraints = (t.batch_id == target, t.archive_gen_id.is_(None),
                   func.trim(func.coalesce(t.class_name, "")) == class_name.strip(),
                   or_(t.teacher_id == tp.id, t.teacher_id.is_(None)),
                   or_(t.status.is_(None), t.status == "", t.status == "approved"))
    names = _subj_scope_for(db, t, [subject], *constraints)
    return db.query(t).filter(t.subject.in_(list(names)), *constraints)


@router.delete("/timetable-subject")
def teacher_delete_tt_subject(subject: str, db: Session = Depends(get_db), current_user=Depends(get_teacher),
                              expected: Optional[List[int]] = None, batch_id: Optional[int] = None,
                              class_name: Optional[str] = None):
    """Delete only the selected subject within one batch, class and current generation."""
    tp = get_teacher_profile(current_user, db)
    from models import TimetableEntry
    subject = (subject or "").strip()
    if not subject:
        raise HTTPException(status_code=400, detail="Subject is required")
    t = TimetableEntry
    query = _tt_subject_query(db, tp, subject, batch_id, class_name)
    rows = query.with_entities(t.id, t.teacher_id, t.subject, t.class_name, t.archive_gen_id, t.status).with_for_update().all()
    allowed = [row.id for row in rows if _can_delete_schedule(tp, row)]
    if not allowed and not any(_subj_eq(subject, name) for name in tp.subjects or []):
        raise HTTPException(status_code=403, detail="This subject is not assigned to you")
    if expected is not None and set(allowed) != set(expected):
        raise HTTPException(status_code=409, detail="Timetable changed. Refresh and review the entries before deleting.")
    n = 0
    for start in range(0, len(allowed), 500):
        n += query.filter(t.id.in_(allowed[start:start + 500])).delete(synchronize_session=False)
    db.commit()
    return {"deleted": n, "message": f"{n} entries deleted for {subject}"}

# ===== TEACHER: SEND NOTIFICATION TO STUDENTS =====
def _norm_sub(s):
    return re.sub(r"\s+", " ", (s or "").strip().lower())

def _teacher_subjects(tp):
    return [s for s in (tp.subjects or []) if (s or "").strip()]

def _students_for_subject(db, subject):
    """v93: active students jinki profile subjects mein ye subject hai (case-insensitive)."""
    from models import User, StudentProfile
    want = _norm_sub(subject)
    out = []
    rows = (db.query(StudentProfile).join(User, StudentProfile.user_id == User.id)
            .filter(User.is_active == True, User.role == "student").all())
    for sp in rows:
        subs = {_norm_sub(x) for x in (sp.subjects or []) if (x or "").strip()}
        if want in subs:
            out.append(sp)
    return out


def _students_for_subject_class(db, subject, cls):
    """Class-AWARE match: subject NAME + CLASS dono. Isse Mathematics(10) aur
    Mathematics(12), Data Entry Operations(10/12), Economics, Painting etc. kabhi
    merge nahi hote. cls = '10' / '12' (blank ho to sirf naam se — legacy)."""
    from models import User, StudentProfile
    cls = str(cls or "").strip()
    out = []
    rows = (db.query(StudentProfile).join(User, StudentProfile.user_id == User.id)
            .filter(User.is_active == True, User.role == "student").all())
    for sp in rows:
        scls = str(getattr(sp, "class_level", "") or "").strip()
        if cls and scls != cls:
            continue
        if not sp.subjects:
            continue
        if _SR is not None:
            tkey = _SR.canon_key(subject, scls)
            hit = any(_SR.canon_key(x, scls) == tkey for x in sp.subjects)
        else:
            hit = _subj_key(subject) in {_subj_key(x) for x in sp.subjects}
        if hit:
            out.append(sp)
    return out

def _my_students(db, tp):
    """Used by the production video fan-out. Never widen an empty scope to everyone."""
    from models import StudentProfile as S
    try:
        match = _teacher_directory_matcher(tp, db)
        if not match.owned:
            return []
        return [row for row in _directory_students(db, S.user_id).yield_per(500) if match(row)[1]]
    except Exception:
        # The legacy caller treats a raised exception as permission to send to all.
        import logging
        logging.getLogger(__name__).exception("Could not determine assigned students")
        return []


def _teacher_notification_groups(db, profile):
    """Use the same active directory as counts, search, preview and sends."""
    from models import StudentProfile as S
    from collections import defaultdict
    groups = defaultdict(set)
    match = _teacher_directory_matcher(profile, db)
    if match.owned:
        for row in _directory_students(db, S.user_id).yield_per(500):
            cls, courses = match(row)
            for item in courses:
                groups[(match.catalog.display(item), cls)].add(row.user_id)
    return groups, bool(match.owned)



def _tn_profile(db, uid, serial=False):
    """Serialize send intents by teacher, including requests reaching other workers."""
    T = TeacherProfile
    if serial and db.get_bind().dialect.name == "sqlite":
        # SQLite ignores SELECT FOR UPDATE. Obtain the writer lock before the receipt check.
        db.execute(T.__table__.update().where(T.user_id == uid).values(id=T.id))
    q = db.query(T.id, T.subjects, T.subject_classes).filter(T.user_id == uid)
    profile = (q.with_for_update() if serial else q).first()
    if not profile:
        raise HTTPException(404, "Teacher profile not found")
    return profile


@router.get("/notify-targets")
def teacher_notify_targets(db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    profile = _tn_profile(db, current_user.id)
    groups, scoped = _teacher_notification_groups(db, profile)
    visible = _teacher_sees_students(profile, db)
    subjects = [{"key": f"{subject}|{cls}", "name": subject, "class": cls,
                 "count": len(ids) if visible else None}
                for (subject, cls), ids in groups.items()]
    subjects.sort(key=lambda x: (-(x["count"] or 0), x["name"], x["class"]))
    return {"subjects": subjects, "all_count": len(set().union(*groups.values())) if visible else None,
            "scoped": scoped}


def _tn_key(uid, key):
    import hashlib
    if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9_-]{16,80}", key):
        raise HTTPException(400, "Invalid send reference. Reopen Notify students.")
    # Reuse the indexed sent-log batch identifier as a receipt. Never accept a raw batch ID.
    return "tn" + hashlib.sha256(f"notice:{uid}:{key}".encode()).hexdigest()[:32]


def _tn_receipt(batch, label, count, duplicate, push_queued=None):
    target = "student inboxes" if count is None else f"{count} student inbox{'es' if count != 1 else ''}"
    message = ("Already sent to " if duplicate else "Sent to ") + target + "."
    if push_queued is True:
        message += " Phone notifications queued."
    elif push_queued is False:
        message += " Phone notifications unavailable."
    return {"ok": True, "found": True, "message": message, "count": count, "batch_key": batch,
            "label": label, "duplicate": duplicate, "push_queued": push_queued}


def _tn_previous(db, uid, batch, visible, expected=None):
    n = Notification
    q = db.query(n.id, n.batch_label).filter(n.sender_id == uid, n.sender_role == "teacher",
                                          n.notif_type == "teacher_message", n.batch_key == batch)
    if db.get_bind().dialect.name == "mysql":
        from admin_routes import _sent_indexed
        q = _sent_indexed(db, q)
    if expected is not None:
        # Use a current read after waiting for another worker, even under InnoDB REPEATABLE READ.
        q = q.with_for_update()
        row = q.add_columns(n.title, n.message).first()
        if row and (row.title, row.message, row.batch_label) != expected:
            raise HTTPException(409, "This send reference was already used. Start a new notification.")
    else:
        row = q.first()
    if not row:
        return None
    count = None
    if visible:
        # No repeated title/message payload on the wire when confirming a large send.
        count = (len(q.with_entities(n.id).all()) if expected is not None else q.count())
    return _tn_receipt(batch, row.batch_label, count, True)


@router.get("/notify-status/{client_key}")
def teacher_notify_status(client_key: str, response: Response, db: Session = Depends(get_db),
                          current_user=Depends(get_teacher)):
    response.headers["Cache-Control"] = "private, no-store"
    uid = current_user.id
    batch = _tn_key(uid, client_key)
    visible = _teacher_sees_students(_tn_profile(db, uid), db)
    return _tn_previous(db, uid, batch, visible) or {"ok": True, "found": False}


def _tn_write_inboxes(db, recipients, title, message, uid, batch, label):
    """One INSERT SELECT per chunk. Bind long text once and commit all chunks together."""
    from sqlalchemy import literal, select
    from datetime import timezone
    users = User.__table__
    inbox = Notification.__table__
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    cols = ["user_id", "title", "message", "notif_type", "is_read", "sender_id",
            "sender_role", "batch_key", "batch_label", "created_at"]
    vals = [title, message, "teacher_message", False, uid, "teacher", batch, label, now]
    for i in range(0, len(recipients), 800):
        ids = recipients[i:i+800]
        source = select(users.c.id, *(literal(v) for v in vals)).where(
            users.c.id.in_(ids), users.c.is_active == True, users.c.role == "student")
        res = db.execute(inbox.insert().from_select(cols, source, include_defaults=False))
        if res.rowcount is not None and res.rowcount >= 0 and res.rowcount != len(ids):
            raise HTTPException(409, "Student access changed. Refresh the audience and try again.")


@router.post("/notify")
def teacher_notify(payload: dict, db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    import uuid
    from models import _notif_clean
    from sqlalchemy.exc import DBAPIError
    uid, sender = current_user.id, current_user.name
    key = payload.get("client_key", None)
    batch = _tn_key(uid, key if key is not None else uuid.uuid4().hex)
    for field in ("title", "message", "subject"):
        value = payload.get(field, "")
        if not isinstance(value, str) or re.search(r"[\x00\ud800-\udfff]", value):
            raise HTTPException(400, "Check the title, message and audience.")
    title, msg = (_notif_clean(payload.get(k, "").strip()) for k in ("title", "message"))
    subject = payload.get("subject", "").strip()
    if not title or not msg:
        raise HTTPException(400, "Title and message must include text.")
    if len(title) > 160 or len(msg.encode("utf-8")) > 65535:
        raise HTTPException(400, "Shorten the title or message and try again.")
    name, sep, requested = subject.partition("|")
    if sep and (not name or not requested or "|" in requested):
        raise HTTPException(400, "Choose a valid subject and class.")
    label = name if subject else "All My Students"
    if requested:
        label += " (Class unspecified)" if requested == "?" else f" (Class {requested})"
    if len(label) > 160:
        raise HTTPException(400, "This audience name is too long.")
    sender = (_notif_clean(sender or "") or "Teacher")[:198 - len(title)].rstrip()
    full_title = sender + ": " + title
    for attempt in range(2):
        try:
            profile = _tn_profile(db, uid, serial=True)
            visible = _teacher_sees_students(profile, db)
            if key is not None:
                previous = _tn_previous(db, uid, batch, visible, (full_title, msg, label))
                if previous:
                    db.commit()
                    return previous
            groups, _ = _teacher_notification_groups(db, profile)
            if subject:
                # Preserve legacy subject-only requests and the class-aware picker.
                from subject_identity import catalog
                cat = catalog(db)
                targets = set()
                for (display, cls), ids in groups.items():
                    if requested and requested != cls:
                        continue
                    target = cat.resolve(name, cls)
                    if target and cat.display(target) == display:
                        targets.update(ids)
            else:
                targets = set().union(*groups.values())
            if not targets:
                raise HTTPException(400, "No matching students. Check your assigned subjects and class.")
            recipients = sorted(targets)
            _tn_write_inboxes(db, recipients, full_title, msg, uid, batch, label)
            db.commit()
            break
        except DBAPIError as exc:
            db.rollback()
            code = getattr(exc.orig, "pgcode", None) or (exc.orig.args or [None])[0]
            if not attempt and code in (1205, 1213, "40001", "40P01"):
                continue
            raise HTTPException(503, "Could not confirm delivery. Check your send status.") from exc
        except Exception:
            db.rollback()
            raise
    # Core inserts bypass ORM push hooks. Queue once, after commit, with the enrolled role known.
    queued = False
    try:
        import push_service
        queued = push_service.enqueue_student_notice(recipients, full_title, msg, batch)
    except Exception:
        import logging
        logging.getLogger(__name__).warning("Student notice saved but push could not be queued")
    return _tn_receipt(batch, label, len(recipients) if visible else None, False, bool(queued))


def _teacher_sent_scope(db, current_user):
    """Require the same student visibility grant used by the Sent by Me tab."""
    tp = db.query(TeacherProfile.id).filter(TeacherProfile.user_id == current_user.id).first()
    if not _teacher_sees_students(tp, db):
        raise HTTPException(403, "You need access to My Students to view notification history.")
    return db.query(Notification).filter(
        Notification.sender_id == current_user.id, Notification.sender_role == "teacher",
        Notification.batch_key.isnot(None), Notification.batch_key != "")


def _teacher_sent_rows(db, q):
    # Reuse the same scoped SQL and time formatting as the admin views report.
    from admin_routes import _sent_summary
    items = _sent_summary(db, q)
    for item in items:
        if item["label"] == "Everyone":
            item["label"] = "Students"
    return items


@router.get("/notify-log")
def teacher_notify_log(db: Session = Depends(get_db), current_user=Depends(get_teacher),
                       limit: int = 0, offset: int = 0, search: str = ""):
    """Own sends. Only a positive limit switches from the legacy array to a page."""
    from admin_routes import _sent_page
    q = _teacher_sent_scope(db, current_user)
    search = search.strip()
    if limit < 0 or offset < 0 or len(search) > 200:
        raise HTTPException(400, "Check the page or shorten the search.")
    if not limit and not search:
        return _teacher_sent_rows(db, q)
    keys, total = _sent_page(db, q, search, offset, min(limit, 100))
    items = _teacher_sent_rows(db, q.filter(Notification.batch_key.in_(keys))) if keys else []
    return {"items": items, "total": total} if limit else items


@router.get("/notify-log/{batch_key}")
def teacher_notify_log_detail(batch_key: str, db: Session = Depends(get_db),
                              current_user=Depends(get_teacher), status: str = "",
                              offset: int = 0, limit: int = 0):
    from sqlalchemy import String, type_coerce
    q = _teacher_sent_scope(db, current_user).filter(Notification.batch_key == batch_key)
    rows = _teacher_sent_rows(db, q)
    if not rows:
        raise HTTPException(404, "Batch not found")
    if status == "viewed":
        q = q.filter(Notification.is_read.is_(True))
    elif status == "pending":
        q = q.filter(Notification.is_read.isnot(True))
    elif status == "clicked":
        q = q.filter(Notification.clicked_at.isnot(None))
    elif status:
        raise HTTPException(400, "Unknown view status")
    if limit < 0 or offset < 0:
        raise HTTPException(400, "Check the page.")
    result = rows[0]
    order = ((Notification.clicked_at.desc(), Notification.id.desc()) if status == "clicked"
             else (Notification.is_read.is_(True).desc(), Notification.read_at.desc(), Notification.id.desc()))
    page = q.with_entities(Notification.id.label("nid")).order_by(*order)
    if limit:
        page = page.limit(min(limit, 100)).offset(offset)
    page = page.subquery()
    recipients = (db.query(User.name, type_coerce(User.role, String), Notification.is_read,
                           Notification.read_at, Notification.clicked_at)
                  .select_from(page).join(Notification, Notification.id == page.c.nid)
                  .outerjoin(User, User.id == Notification.user_id)
                  .order_by(*order))
    result["recipients"] = [
        {"name": name or "Student", "role": role or "", "read": bool(read),
         "read_at": ist_iso(read_at), "clicked": clicked_at is not None, "clicked_at": ist_iso(clicked_at)}
        for name, role, read, read_at, clicked_at in recipients
    ]
    if not limit and not status:
        # Older clients show the unpaged list in read-first, reverse-name order.
        result["recipients"].sort(key=lambda r: (r["read"], r["name"].lower()), reverse=True)
    return result


# ===== STUDY MATERIAL (PDF upload to DB) =====
@router.post("/material")
async def upload_material(
    file: UploadFile = File(...),
    subject: str = Form(...),
    class_name: str = Form("Class 12"),
    chapter: str = Form(""),
    material_type: str = Form("notes"),   # notes | dpp | test | other
    title: str = Form(""),
    category: str = Form(""),
    duration_min: int = Form(0),
    batch_id: int = Form(0),               # batch-scoped upload (0 = global/all courses)
    db: Session = Depends(get_db),
    current_user=Depends(get_teacher)
):
    import base64
    from models import Material
    tp = get_teacher_profile(current_user, db)
    raw = await file.read()
    if len(raw) > 20 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="File is larger than 20MB. Please use a smaller PDF.")
    b64 = __import__("r2_storage").store_file_value(__import__("r2_storage").new_key("materials", (file.filename or "file.pdf")), raw, (file.content_type or "application/pdf"))
    if _SR is not None:
        subject = _SR.canon_display(subject.strip(), class_name)
    # v123: class hamesha subject ke official class se resolve karo — single-class
    # subject (Social Science=10, Physics=12) pe galat/hardcoded class kabhi save
    # na ho. Dual-class subject (English/Hindi/DEO) me jo class aayi hai use rakho.
    _cls_fixed = _subj_class_digits(db, subject.strip())
    if _cls_fixed:
        class_name = "Class " + _cls_fixed
    elif not class_name.strip():
        class_name = "Class 12"   # legacy default (unknown/dual-class, kuch nahi bheja)
    m = Material(
        teacher_id=tp.id, teacher_name=current_user.name, subject=subject.strip(),
        class_name=class_name.strip(), chapter=chapter.strip(),
        material_type=material_type.strip(), title=(title.strip() or file.filename),
        category=(category.strip() or None),
        filename=file.filename, content_b64=__import__("r2_storage").normalize(b64, "materials", (getattr(file, "content_type", None) or "application/pdf")),
        duration_min=(duration_min or None),
        batch_id=(batch_id or None)
    )
    db.add(m); db.commit(); db.refresh(m)
    # Notify students who have this subject
    try:
        from models import StudentProfile
        label = {"notes": "Class Notes", "dpp": "DPP", "test": "Test"}.get(m.material_type, (m.category or "Material"))
        sps = db.query(StudentProfile).options(defer(StudentProfile.photo_b64)).all()
        _nk = _subj_norm(subject.strip())
        _disp = _name_honorific(current_user.name, getattr(tp, "gender", None))
        for sp in sps:
            if not (sp.subjects and _nk in {_subj_norm(x) for x in sp.subjects} and sp.user):
                continue
            # CLASS scope: Class 10 ka material Class 12 ko na jaaye (teacher merging fix)
            if _cls_fixed:
                s_cls = _cls_digits_t(getattr(sp, "class_level", "") or getattr(sp, "class_name", "") or "")
                if s_cls and s_cls != _cls_fixed:
                    continue
            notify(db, sp.user_id, f"\U0001F4DA New {label}: {subject.strip()}",
                   f"{_disp} has uploaded new {label} for {subject.strip()} ({chapter.strip() or 'General'}). Tap to open the Materials section.",
                   "new_material")
        db.commit()
    except Exception:
        db.rollback()
    return {"id": m.id, "message": "Uploaded successfully!"}

@router.get("/materials")
def teacher_materials(batch: int = 0, db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    from models import Material, Batch
    tp = get_teacher_profile(current_user, db)
    q = db.query(Material).options(defer(Material.content_b64)).filter(
        Material.teacher_id == tp.id, Material.material_type != "answer")
    if batch == -1:
        q = q.filter(Material.batch_id.is_(None))   # -1 = global/legacy only
    elif batch:
        q = q.filter(Material.batch_id == batch)
    ms = q.order_by(Material.created_at.desc()).all()
    bmap = {b.id: b.name for b in db.query(Batch.id, Batch.name).all()}
    return [{"id": m.id, "subject": m.subject, "chapter": m.chapter, "type": m.material_type,
             "title": m.title, "filename": m.filename, "duration_min": m.duration_min,
             "batch_id": getattr(m, "batch_id", None),
             "batch": (bmap.get(getattr(m, "batch_id", None)) if getattr(m, "batch_id", None) else None),
             "date": str(m.created_at)[:10]} for m in ms]

@router.get("/chapter-status")
def chapter_status(subject: str, db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    """For a subject, list chapters from timetable + whether notes/dpp uploaded."""
    from models import TimetableEntry, Material
    chapters = [r[0] for r in db.query(TimetableEntry.chapter).filter(
        TimetableEntry.subject == subject,
        TimetableEntry.entry_type == "chapter").distinct().all() if r[0]]
    mats = db.query(Material).options(defer(Material.content_b64)).filter(Material.subject == subject).all()
    out = []
    for ch in chapters:
        notes = any(m.chapter == ch and m.material_type == "notes" for m in mats)
        dpp = any(m.chapter == ch and m.material_type == "dpp" for m in mats)
        out.append({"chapter": ch, "notes": notes, "dpp": dpp})
    return out

@router.get("/material/{mid}/download")
def teacher_download(mid: int, db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    import base64
    from fastapi import Response
    from models import Material
    m = db.query(Material).options(defer(Material.content_b64)).filter(Material.id == mid).first()
    if not m: raise HTTPException(status_code=404, detail="Not found")
    return __import__("r2_storage").proxy_response(m.content_b64, "application/pdf", _hsafe(m.filename or "file.pdf"), True, sniff=True)

@router.get("/material/{mid}/view")
def teacher_material_view(mid: int, db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    # inline view (download nahi) — teacher class material ko browser me hi kholein
    from models import Material
    m = db.query(Material).options(defer(Material.content_b64)).filter(Material.id == mid).first()
    if not m: raise HTTPException(status_code=404, detail="Not found")
    return __import__("r2_storage").proxy_response(m.content_b64, "application/pdf", _hsafe(m.filename or "file.pdf"), False, sniff=True)

@router.delete("/material/{mid}")
def delete_material(mid: int, db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    from models import Material
    tp = get_teacher_profile(current_user, db)
    m = db.query(Material).options(defer(Material.content_b64)).filter(Material.id == mid, Material.teacher_id == tp.id).first()
    if not m: raise HTTPException(status_code=404, detail="Not found")
    db.delete(m); db.commit()
    return {"message": "Deleted"}

def _copy_material_rows(db, src, targets, teacher_name):
    """Ek Material ko ek YA zyada target batch me COPY karo — same PDF (R2 reference share),
    same subject/chapter/part/type. Original untouched. Har target batch ke subject-wale
    students ko notification jaata hai. Returns naye material ids ki list."""
    from models import Material, StudentProfile, StudentBatch
    made = []
    for tb in targets:
        nm = Material(
            teacher_id=src.teacher_id, teacher_name=(teacher_name or src.teacher_name),
            subject=src.subject, class_name=src.class_name, chapter=src.chapter,
            part=src.part, material_type=src.material_type, category=src.category,
            title=src.title, filename=src.filename,
            content_b64=src.content_b64,          # R2 reference — share-safe (delete DB-only)
            duration_min=src.duration_min, medium=src.medium,
            external_link=getattr(src, "external_link", None),
            approval_status=getattr(src, "approval_status", "approved") or "approved",
            batch_id=tb)
        db.add(nm); db.flush()
        made.append(nm.id)
    db.commit()
    # notify target-batch students who have this subject (best-effort, non-fatal)
    try:
        label = {"notes": "Class Notes", "dpp": "DPP", "test": "Test"}.get(src.material_type, (src.category or "Material"))
        _nk = _subj_norm((src.subject or "").strip())
        for tb in targets:
            sids = [r[0] for r in db.query(StudentBatch.student_id).filter(StudentBatch.batch_id == tb).all()]
            if not sids:
                continue
            sps = db.query(StudentProfile).options(defer(StudentProfile.photo_b64)).filter(StudentProfile.id.in_(sids)).all()
            for sp in sps:
                if not (sp.subjects and _nk in {_subj_norm(x) for x in sp.subjects} and sp.user):
                    continue
                notify(db, sp.user_id, f"\U0001F4DA New {label}: {(src.subject or '').strip()}",
                       f"New {label} for {(src.subject or '').strip()} ({(src.chapter or 'General')}). Tap to open the Materials section.",
                       "new_material")
        db.commit()
    except Exception:
        db.rollback()
    return made

@router.post("/material/{mid}/copy")
def teacher_material_copy(mid: int, payload: dict = Body(...), db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    """Teacher apni class material ko ek ya zyada doosre batch me copy kare (MAT-2)."""
    from models import Material
    tp = get_teacher_profile(current_user, db)
    src = db.query(Material).filter(Material.id == mid, Material.teacher_id == tp.id).first()
    if not src:
        raise HTTPException(status_code=404, detail="Material not found")
    targets = _copy_target_batches(payload)
    if not targets:
        raise HTTPException(status_code=400, detail="Select at least one target batch")
    made = _copy_material_rows(db, src, targets, current_user.name)
    return {"ok": True, "ids": made, "count": len(made), "batches": len(targets)}

# ===== TEACHER PROFILE & SUBJECT SELECTION (class-wise) =====
@router.get("/task-stats")
def teacher_task_stats(period: str = "month", frm: str = "", to: str = "",
                       db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    """Collab-aware video-task stats for the teacher, filtered by period:
    week | month | lifetime | custom (frm/to = YYYY-MM-DD). Returns assigned/submitted/
    pending/on-time/delayed/rejected + projects, for a task-based dashboard."""
    from models import VideoTask
    from sqlalchemy import or_ as _or
    from datetime import datetime as _dtm, timedelta as _td, date as _date
    tp = get_teacher_profile(current_user, db)
    now = ist_now()
    dt0 = dt1 = None
    period = (period or "month").lower()
    if period == "week":
        d0 = (now - _td(days=now.weekday())).date()
        dt0 = _dtm.combine(d0, _dtm.min.time())
    elif period == "month":
        dt0 = _dtm(now.year, now.month, 1)
    elif period == "lifetime":
        dt0 = None
    elif period == "custom":
        try:
            if frm:
                dt0 = _dtm.combine(_date.fromisoformat(frm), _dtm.min.time())
            if to:
                dt1 = _dtm.combine(_date.fromisoformat(to), _dtm.max.time())
        except Exception:
            dt0 = None
    try:
        from video_tasks import _collab_all_ids as _cai
    except Exception:
        _cai = None
    q = db.query(VideoTask).filter(
        _or(VideoTask.teacher_id == tp.id,
            VideoTask.collab_teacher_ids.like("%" + str(tp.id) + "%")))
    if dt0 is not None:
        q = q.filter(VideoTask.created_at >= dt0)
    if dt1 is not None:
        q = q.filter(VideoTask.created_at <= dt1)
    cand = q.all()
    assigned = submitted = pending = on_time = delayed = rejected = projects = 0
    for t in cand:
        try:
            if t.teacher_id != tp.id and (not _cai or tp.id not in _cai(t)):
                continue
        except Exception:
            if t.teacher_id != tp.id:
                continue
        if bool(getattr(t, "is_old", False)):
            continue
        if (getattr(t, "status", "") or "") == "rejected" or (getattr(t, "proposal_ok", "") or "") == "rejected":
            rejected += 1
            continue
        if (t.kind or "normal") in ("one_shot", "rapid_revision", "project"):
            if t.submitted_at:
                projects += 1
            continue
        assigned += 1
        if t.submitted_at:
            submitted += 1
            # on_time HAMESHA current deadline se (admin ne submission ke baad deadline aage
            # kar di ho to stale 'delayed' apne aap 'on time' ho jaaye)
            _ot = (bool(t.submitted_at <= t.deadline) if t.deadline else t.on_time)
            if _ot is True:
                on_time += 1
            elif _ot is False:
                delayed += 1
        else:
            pending += 1
    return {"period": period, "assigned": assigned, "submitted": submitted, "pending": pending,
            "on_time": on_time, "delayed": delayed, "rejected": rejected, "projects": projects,
            "done": submitted}


def _teacher_real_subject_classes(db, tp):
    """Subjects for the 'Propose a Video' dropdown, based on the teacher's ACTIVE workspace(s).
    BUG FIX: moving a teacher to UG-PG / BOSSE deactivates their NIOS category but does NOT clear
    the old `subject_classes` — so stale NIOS subjects (e.g. 'Political Science · Class 12') leaked
    into the propose dropdown for college teachers who were never given them. Now the list is built
    from the teacher's active category assignments, and NIOS subjects show only if the NIOS
    workspace is still active for that teacher."""
    stored = tp.subject_classes or []
    try:
        from category_models import (Category, TeacherCategory,
                                     TeacherCategorySubject, CategorySubject)
    except Exception:
        return stored
    tcs = db.query(TeacherCategory).filter(TeacherCategory.teacher_id == tp.id,
                                           TeacherCategory.status == "active").all()
    if not tcs:
        return stored   # legacy pure-NIOS teacher (no category system) — unchanged
    cat_by_id = {c.id: c for c in db.query(Category).filter(
        Category.id.in_([t.category_id for t in tcs])).all()}
    nios_active = any((cat_by_id.get(t.category_id) and (cat_by_id[t.category_id].internal_key or "") == "nios") for t in tcs)
    noncat_ids = [t.category_id for t in tcs
                  if cat_by_id.get(t.category_id) and (cat_by_id[t.category_id].internal_key or "") != "nios"]
    out, seen = [], set()
    if noncat_ids:
        rows = db.query(TeacherCategorySubject).filter(
            TeacherCategorySubject.teacher_id == tp.id,
            TeacherCategorySubject.category_id.in_(noncat_ids)).all()
        sid_cat = {r.category_subject_id: r.category_id for r in rows}
        if sid_cat:
            subs = db.query(CategorySubject).filter(
                CategorySubject.id.in_(list(sid_cat.keys())),
                CategorySubject.status == "active").order_by(
                CategorySubject.display_order, CategorySubject.name).all()
            for cs in subs:
                nm = (cs.name or "").strip()
                if not nm or nm.lower() in seen:
                    continue
                seen.add(nm.lower())
                c = cat_by_id.get(sid_cat.get(cs.id))
                lbl = ((getattr(c, "short_name", None) or getattr(c, "display_name", None) or "") if c else "")
                out.append({"subject": nm, "class": lbl})
    # NIOS subjects only for a pure-NIOS teacher. If the teacher has ANY non-NIOS workspace
    # (UG-PG / BOSSE), stale NIOS subjects are never shown — a college teacher sees only their
    # college subjects (+ the General option added on the frontend).
    if not noncat_ids:
        for sc in stored:
            if not isinstance(sc, dict):
                continue
            nm = (sc.get("subject") or "").strip()
            if nm and nm.lower() not in seen:
                seen.add(nm.lower())
                out.append(sc)
    return out


@router.get("/profile")
def teacher_profile(db: Session = Depends(get_db), current_user=Depends(get_teacher), workspace: bool = False):
    # Login needs a photo flag, never the full photo or any password columns.
    T = TeacherProfile
    tp = db.query(T.id, T.subjects, T.subject_classes, T.gender, T.phone, T.batch,
                  T.feature_overrides, func.length(T.photo_b64).label("photo_length")).filter(
                      T.user_id == current_user.id).first()
    if not tp:
        raise HTTPException(status_code=404, detail="Teacher profile not found")
    sc = tp.subject_classes or []
    result = {
        "name": current_user.name,
        "user_id": current_user.user_id,
        "gender": tp.gender,
        "subjects": tp.subjects or [],
        "subject_classes": sc,
        "propose_subjects": _teacher_real_subject_classes(db, tp),
        "phone": tp.phone,
        "batch": tp.batch,
        "has_photo": bool(tp.photo_length),
        "can_see_students": _teacher_sees_students(tp, db),
        "needs_subjects": len(sc) == 0
    }
    if workspace and sc:
        from category_routes import _teacher_workspace_menu
        result["workspace"] = _teacher_workspace_menu(db, tp)
        result["work_policy"] = _teacher_work_policy_for(db, tp.id)
    return result


@router.get("/available-subjects")
def teacher_available_subjects(class_level: str, db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    # UG-PG (college) subjects — non-NIOS category papers (same source as production /subjects)
    if (class_level or "").strip().upper() in ("UG-PG", "UG_PG", "UGPG"):
        out, seen = [], set()
        try:
            from category_models import Category, CategorySubject
            noncat = [c.id for c in db.query(Category).filter(Category.internal_key != "nios").all()]
            if noncat:
                for cs in db.query(CategorySubject).filter(CategorySubject.category_id.in_(noncat)).all():
                    nm = (cs.name or "").strip()
                    if nm and nm.lower() not in seen:
                        seen.add(nm.lower())
                        out.append({"name": nm, "code": ""})
        except Exception:
            pass
        return sorted(out, key=lambda x: x["name"].lower())
    from subject_identity import active_options
    return [{"name": s["name"], "code": s["code"]} for s in active_options(db, class_level)]


@router.post("/set-subjects")
def teacher_set_subjects(payload: dict, db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    tp = get_teacher_profile(current_user, db)
    board = (payload.get("board") or "").strip()   # NIOS | BOSSE | UG-PG
    selections = payload.get("selections", [])   # [{"subject":..,"class":"10"/"12"/"UG-PG"/"BOSSE"}]
    # BOSSE board = board-update videos, koi subject nahi — ek marker se setup complete
    if board.upper() == "BOSSE" and not selections:
        selections = [{"subject": "Board Updates", "class": "BOSSE"}]
    # BOSSE teacher ko UG-PG jaisa NON-NIOS workspace do (NIOS syllabus/doubts nahi).
    # Ek "BOSSE Board Updates" category (DU-SOL jaisi limited features) ensure karke usme
    # assign karo, aur NIOS assignment deactivate — taaki portal college-teacher jaisa dikhe.
    if board.upper() == "BOSSE":
        try:
            import category_models as _CM
            import category_service as _CS
            from category_models import (Category as _Cat, TeacherCategory as _TC,
                                         FEATURE_KEYS as _FK)
            # BOSSE = specially video-tasks portal. Curated sections only:
            # Dashboard, My Subjects, My Tasks, Material Checker, Notifications, Profile.
            _BOSSE_ON = {"dashboard", "my_subjects", "my_tasks", "material_checker",
                         "performance", "notifications", "profile"}
            _bcat = _CM._ensure_category(db, "bosse", "BOSSE Board Updates", "BOSSE", 3, _BOSSE_ON)
            db.flush()
            # enforce the curated feature set (existing category bhi update ho)
            try:
                _CS.set_features(db, _bcat.id, {k: (k in _BOSSE_ON) for k in _FK})
            except Exception:
                pass
            _ex = db.query(_TC).filter(_TC.teacher_id == tp.id,
                                       _TC.category_id == _bcat.id).first()
            if _ex:
                _ex.status = "active"
            else:
                db.add(_TC(teacher_id=tp.id, category_id=_bcat.id, status="active"))
            # NIOS workspace hata do (BOSSE teacher ko NIOS sections nahi chahiye)
            _nios = db.query(_Cat).filter(_Cat.internal_key == "nios").first()
            if _nios:
                for _tc in db.query(_TC).filter(_TC.teacher_id == tp.id,
                                                _TC.category_id == _nios.id).all():
                    _tc.status = "inactive"
        except Exception:
            pass
    if not selections:
        raise HTTPException(status_code=400, detail="Select at least 1 subject")
    # NIOS assignments are registered class/code pairs. Other boards have their own papers.
    from subject_identity import active_options, catalog, normalize_class
    if not isinstance(selections, list):
        raise HTTPException(422, "Choose subjects from the list.")
    checked, offered, seen = [], {}, set()
    for x in selections:
        if not isinstance(x, dict):
            raise HTTPException(422, "Choose subjects from the list.")
        raw = str(x.get("class") or x.get("class_level") or x.get("class_name") or "").strip()
        if raw.upper() in ("UG-PG", "BOSSE") and isinstance(x.get("subject"), str) and x["subject"].strip():
            checked.append(dict(x))
            continue
        level = normalize_class(raw)
        if not level:
            raise HTTPException(422, "Select the class for each subject.")
        cat = catalog(db)
        item = _assignment_subject(cat, x)
        if level not in offered:
            offered[level] = {s["code"] for s in active_options(db, level)}
        if not item or item["code"] not in offered[level]:
            raise HTTPException(422, "Choose an available subject for Class " + level + ".")
        if (level, item["code"]) not in seen:
            checked.append({"class": level, "subject": cat.display(item)})
            seen.add((level, item["code"]))
    selections = checked
    tp.subject_classes = selections
    tp.subjects = sorted({s.get("subject") for s in selections if s.get("subject")})
    db.commit()
    return {"message": "Subjects save ho gaye!", "subjects": tp.subjects, "board": board}

# ===== TEACHER: VIEW TIMETABLE (by their subjects, admin-uploaded) =====
def _schedule_filter(tp, names):
    # Explicit ownership wins. Only admin imports without a teacher may use
    # the subject+grade fallback. Class aliases are checked after this SQL filter.
    from models import TimetableEntry as T
    from sqlalchemy import and_, or_
    return and_(T.archive_gen_id.is_(None),
                or_(T.status.is_(None), T.status.in_(("", "approved"))),
                or_(T.teacher_id == tp.id, and_(T.teacher_id.is_(None), T.subject.in_(list(names)))))


def _live_schedule_batch(b, today):
    return (_catalog43.available(b) and _catalog43.mode(b) == "live"
            and (not b.end_date or b.end_date >= today))


def _schedule_rows(db, tp, entries, batches=None, history=False):
    """Validate the batch independently of the client, without loading any banners."""
    from models import Batch as B
    ids = {e.batch_id for e in entries if e.batch_id is not None}
    if batches is None:
        batches = (db.query(B.id, B.mode, B.name, B.active, B.status, B.archived_at,
                            B.start_date, B.end_date, B.class_level).filter(B.id.in_(ids)).all() if ids else [])
    by_id = {b.id: b for b in batches}
    today = ist_today()
    keys, mapped = _teacher_classkeys(tp)
    def visible(e):
        b = by_id.get(e.batch_id)
        if e.batch_id is not None:
            if not b or _catalog43.mode(b) != "live":
                return False
            if not (history and e.completed) and not _live_schedule_batch(b, today):
                return False
            if e.entry_date and ((b.start_date and e.entry_date < b.start_date)
                                 or (b.end_date and e.entry_date > b.end_date)):
                return False
        if e.teacher_id is not None:
            return e.teacher_id == tp.id
        cl = (e.class_name or "").strip() or (b.class_level if b else "")
        return not mapped or not cl or _tt_entry_key(e.subject, cl) in keys
    return [e for e in entries if visible(e)]


def _scheduled_ids(db, tp, batches):
    from models import TimetableEntry as T
    today = ist_today()
    live = [b.id for b in batches if _live_schedule_batch(b, today)]
    if not live:
        return set()
    names = _subj_scope_for(db, T, tp.subjects or [], T.batch_id.in_(live), T.archive_gen_id.is_(None))
    # Only different assignment/date combinations, not complete lesson plans.
    rows = db.query(T.batch_id, T.teacher_id, T.class_name, T.subject, T.entry_date).filter(
        T.batch_id.in_(live), _schedule_filter(tp, names)).distinct().all()
    return {e.batch_id for e in _schedule_rows(db, tp, rows, batches)}


def _guard_live_targets(db, tp, ids):
    """Recheck assigned live destinations before staging any timetable writes."""
    from models import Batch as B
    ids = {i for i in ids if i is not None}
    if not ids:
        return
    rows = db.query(B).options(defer(B.banner_b64)).filter(B.id.in_(ids)).all()
    if ids != _scheduled_ids(db, tp, rows):
        raise HTTPException(409, "Select one of your assigned live batches. Refresh your timetable and try again.")


@router.get("/my-timetable")
def my_timetable(db: Session = Depends(get_db), current_user=Depends(get_teacher),
                 permissions: bool = False, week_start: Optional[date] = None):
    """Teacher timetable or seven IST calendar dates from week_start, inclusive."""
    from models import TimetableEntry
    from sqlalchemy import or_
    tp = _schedule_profile(current_user, db)
    subs = tp.subjects or []
    days = ()
    if week_start is not None:
        # Dates are civil dates in the timetable. Do not convert through UTC.
        if week_start > date.max - timedelta(days=6):
            raise HTTPException(422, "Choose a valid seven-day window")
        days = (TimetableEntry.entry_date.between(week_start, week_start + timedelta(days=6)),)
    # Match subject aliases inside the same date window. Never load report
    # history or unpublished shift plans for a seven-day summary.
    scope = _subj_scope_for(db, TimetableEntry, subs, *days)
    es = db.query(TimetableEntry).options(defer(TimetableEntry.shift_plan)).filter(
        _schedule_filter(tp, scope), *days
    ).order_by(TimetableEntry.subject, TimetableEntry.entry_date).all()
    es = _schedule_rows(db, tp, es)
    es.sort(key=lambda e: (e.subject or "", str(e.entry_date or ""), clock_sort(e.time_text), e.id))
    rows = [_serialize_tt(e, scope.get(e.subject)) for e in es]
    if permissions:
        for d, e in zip(rows, es):
            d["can_delete"] = _can_delete_schedule(tp, e)
    return _tag_tt_batches(db, rows)


def _tag_tt_batches(db, rows):
    """Resolve batch labels once, including retired names missing from the picker.
    Neither a display name nor a session is a timetable identity."""
    from models import Batch
    ids = {r["batch_id"] for r in rows if r.get("batch_id") is not None}
    if ids:
        meta = {b.id: b for b in db.query(Batch.id, Batch.name, Batch.session, Batch.code)
                .filter(Batch.id.in_(ids))}
        for r in rows:
            b = meta.get(r.get("batch_id"))
            if b:
                r.update(batch_name=b.name or "", batch_session=b.session or "", batch_code=b.code or "")
    return rows


def _tt_running(db, entries):
    """Do not copy materials or reports into a different run of a course."""
    from models import Batch
    ids = {e.batch_id for e in entries if e.batch_id is not None}
    live = {}
    if ids:
        live = {b.id: b for b in db.query(Batch.id, Batch.start_date, Batch.end_date).filter(
            Batch.id.in_(ids), Batch.active.isnot(False), Batch.archived_at.is_(None),
            func.lower(func.coalesce(Batch.status, "")).notin_(("archived", "completed", "draft", "inactive")))}
    def eligible(e):
        if e.archive_gen_id is not None or e.status not in (None, "", "approved"):
            return False
        if e.batch_id is None:
            return True
        b = live.get(e.batch_id)
        return bool(b and (not e.entry_date or ((not b.start_date or b.start_date <= e.entry_date)
                            and (not b.end_date or b.end_date >= e.entry_date))))
    return [e for e in entries if eligible(e)]


def _tt_note_links(db, tp, entries):
    """Only a recorded common report can share notes. Never group schedule rows."""
    scope = {e.id: e for e in _tt_running(db, entries)
             if e.completed and _can_delete_schedule(tp, e)}
    plans = {}
    for e in scope.values():
        root = scope.get(e.mirror_of_id)
        if (root and not root.mirror_of_id and _same_report_lesson(root, e)):
            plans.setdefault(root.id, [root]).append(e)
    return {member.id: plan for plan in plans.values() for member in plan}


def _tt_today_row(e, canonical, today, states, links):
    d = _serialize_tt(e, canonical)
    d.update(completed=_class_status(e, today) == "Completed", lesson_id=e.id,
             batch_ids=[e.batch_id] if e.batch_id is not None else [],
             notes="notes" in states[e.id], dpp="dpp" in states[e.id])
    if not d["notes"]:
        targets = [x for x in links.get(e.id, [e]) if "notes" not in states[x.id]]
        d["missing_note_entry_ids"] = sorted(x.id for x in targets)
        d["missing_note_batch_ids"] = sorted({x.batch_id for x in targets if x.batch_id is not None})
    else:
        d.update(missing_note_batch_ids=[], missing_note_entry_ids=[])
    return d


def _today_material_states(db, entries, subjects):
    """Check material availability independently for each timetable entry. No PDF or
    base64 is loaded into Python, including for legacy mirror checks."""
    from sqlalchemy import or_
    from models import Batch, Material
    kinds = {e.id: set() for e in entries}
    if not entries:
        return kinds
    # Bound both queries to today's batches and chapters. Keep the indexed
    # columns bare and include legacy NULL chapters only for untitled slots.
    bids = {e.batch_id for e in entries if e.batch_id is not None}
    chapters = {e.chapter or "" for e in entries}
    chapter_filter = Material.chapter.in_(chapters)
    if "" in chapters:
        chapter_filter = or_(chapter_filter, Material.chapter.is_(None))
    batch_filter = Material.batch_id.is_(None)
    if bids:
        batch_filter = or_(Material.batch_id.in_(bids), batch_filter)
    relevant = (batch_filter, chapter_filter, Material.archive_gen_id.is_(None),
                Material.material_type.in_(("notes", "dpp")))
    scope = _subj_scope_for(db, Material, subjects, *relevant)
    rows = db.query(Material.id, Material.teacher_id, Material.subject, Material.chapter, Material.class_name,
                    Material.part, Material.material_type, Material.batch_id).filter(
                        Material.subject.in_(list(scope)), *relevant,
                        or_(Material.approval_status.is_(None), Material.approval_status != "rejected"),
                        or_(Material.content_b64 != "", Material.external_link != "")).all()
    # A timetable with its own batch only receives global material if that
    # batch explicitly inherits global content (student material filter).
    global_batches = {None}
    if bids and any(m.batch_id is None for m in rows):
        global_batches.update(i for i, in db.query(Batch.id).filter(
            Batch.id.in_(bids), Batch.standalone.is_(False)))
    by_chapter = {}
    for m in rows:
        by_chapter.setdefault((_subj_norm(m.subject), m.chapter or ""), []).append(m)
    def level(x):
        return _cls_digits_t(x) or (x or "").strip().casefold()
    by_id = {e.id: e for e in entries}
    matches = {}
    candidates = {}
    for e in entries:
        for m in by_chapter.get((_subj_norm(e.subject), e.chapter or ""), []):
            if m.batch_id != e.batch_id and not (m.batch_id is None and e.batch_id in global_batches):
                continue
            if m.teacher_id is not None and e.teacher_id is not None and m.teacher_id != e.teacher_id:
                continue
            if m.part and m.part.strip().casefold() != (e.part or "").strip().casefold():
                continue
            if level(m.class_name) and level(e.class_name) and level(m.class_name) != level(e.class_name):
                # Older uploads stored the PRIMARY grade even in the other
                # batch. Only consider a scoped copy on an explicit mirror.
                root = by_id.get(e.mirror_of_id)
                if (e.completed and root and root.completed and not root.mirror_of_id
                        and _same_report_lesson(root, e) and m.batch_id == e.batch_id
                        and level(m.class_name) == level(root.class_name)):
                    candidates[m.id, e.id] = m.material_type
                continue
            kinds[e.id].add(m.material_type)
            if m.batch_id == e.batch_id:
                matches.setdefault((e.id, m.material_type), []).append(m.id)
    # Verify exact source and destination file equality plus the active
    # lecture. A missing/deleted copy must still offer Upload Notes.
    pairs = {}
    for (copy_id, entry_id), kind in candidates.items():
        if kind not in kinds[entry_id]:
            root_id = by_id[entry_id].mirror_of_id
            for original in matches.get((root_id, kind), ()):
                pairs[root_id, original, copy_id] = (entry_id, kind)
    if pairs:
        from sqlalchemy import LargeBinary, and_, cast, tuple_
        from sqlalchemy.orm import aliased
        from models import Lecture
        src = aliased(Material)
        verified = (db.query(Lecture.timetable_entry_id, src.id, Material.id)
            .select_from(Lecture)
            .join(src, and_(src.teacher_id == Lecture.teacher_id, src.subject == Lecture.subject,
                            src.title == Lecture.title))
            .join(Material, and_(Material.teacher_id == src.teacher_id, Material.filename == src.filename,
                                 Material.title == src.title, Material.part.isnot_distinct_from(src.part)))
            .filter(Lecture.timetable_entry_id.in_({k[0] for k in pairs}),
                    src.id.in_({k[1] for k in pairs}), Material.id.in_({k[2] for k in pairs}),
                    tuple_(Lecture.timetable_entry_id, src.id, Material.id).in_(list(pairs)),
                    Lecture.is_active.is_(True),
                    or_(and_(src.material_type == "notes", Lecture.pdf_b64 != ""),
                        and_(src.material_type == "dpp", Lecture.dpp_b64 != "")),
                    src.content_b64 != "",
                    cast(src.content_b64, LargeBinary) == cast(Material.content_b64, LargeBinary)))
        for key in verified:
            entry_id, kind = pairs[tuple(key)]
            kinds[entry_id].add(kind)
    return kinds


@router.get("/today-classes")
def today_classes(db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    from models import TimetableEntry
    tp = _schedule_profile(current_user, db)
    subs = tp.subjects or []
    today = ist_today()
    from sqlalchemy import or_
    scope = _subj_scope_for(db, TimetableEntry, subs, TimetableEntry.entry_date == today)
    es = db.query(TimetableEntry).options(defer(TimetableEntry.shift_plan)).filter(
        _schedule_filter(tp, scope), TimetableEntry.entry_date == today).order_by(TimetableEntry.id).all()
    es = _schedule_rows(db, tp, es)
    states = _today_material_states(db, es, subs)
    links = _tt_note_links(db, tp, es)
    out = [_tt_today_row(e, scope.get(e.subject), today, states, links) for e in es]
    def _start(row):
        start = _slot_start(row.get("time"))
        return start if start is not None else 24 * 60
    out.sort(key=_start)
    return _tag_tt_batches(db, out)


# ===== TEACHER: REQUEST EXTRA CLASS (needs admin approval) =====
@router.post("/request-class")
def request_class(payload: dict, db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    from models import TimetableEntry, User, UserRole, Notification
    tp = get_teacher_profile(current_user, db)
    subject = (payload.get("subject") or "").strip()
    if subject not in (tp.subjects or []):
        raise HTTPException(status_code=400, detail="This is not your subject")
    edate = None
    if payload.get("date"):
        try:
            from datetime import datetime as _dt
            edate = _dt.strptime(payload["date"], "%Y-%m-%d").date()
        except Exception:
            pass
    day = edate.strftime("%a") if edate else None
    e = TimetableEntry(
        teacher_id=tp.id, subject=subject, class_name=payload.get("class_name", "Class 12"),
        chapter=(payload.get("chapter") or payload.get("topic") or "Extra Class").strip(),
        part=((payload.get("topic") or "").strip() or None),
        entry_date=edate, day=day, time_text=clock_input(payload.get("time"), True, True) or None,
        entry_type="chapter", status="pending"
    )
    db.add(e); db.flush()
    # notify admins
    for adm in db.query(User).filter(User.role == UserRole.admin).all():
        db.add(Notification(user_id=adm.id, title="New Extra Class Request",
                            message=f"{current_user.name} requested an extra class for {subject} ({payload.get('date','')} {payload.get('time','')}). Please approve it.",
                            notif_type="class_request"))
    db.commit(); db.refresh(e)
    return {"id": e.id, "message": "Request sent to the admin! It will appear in the timetable once approved."}

# ===== TEACHER: SUBJECT-WISE STUDENT COUNTS =====


# ===== Server-side test/DPP draft backup (survives browser cache clears / device switch) =====
@router.get("/exam-draft")
def teacher_get_exam_draft(kind: str = "", db: Session = Depends(get_db), me=Depends(get_teacher)):
    from models import ExamDraft
    k = ((kind or "test").strip() or "test")[:40]
    row = db.query(ExamDraft).filter(ExamDraft.user_id == me.id, ExamDraft.kind == k).first()
    return {"kind": k, "data": (row.data if row else ""),
            "updated_at": (row.updated_at.isoformat() if (row and row.updated_at) else "")}


@router.post("/exam-draft")
def teacher_save_exam_draft(payload: dict = Body(...), db: Session = Depends(get_db), me=Depends(get_teacher)):
    from models import ExamDraft
    # ensure exam_drafts.data is LONGTEXT (bilingual 200-MCQ drafts > 64KB) before saving
    try:
        _ensure_exam_columns(db)
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass
    k = ((payload.get("kind") or "test").strip() or "test")[:40]
    data = payload.get("data")
    if data is None:
        data = ""
    if not isinstance(data, str):
        try:
            data = json.dumps(data)
        except Exception:
            data = ""
    if len(data) > 3_000_000:   # text-only drafts are small; guard against abuse
        raise HTTPException(status_code=400, detail="Draft too large")
    row = db.query(ExamDraft).filter(ExamDraft.user_id == me.id, ExamDraft.kind == k).first()
    if not row:
        row = ExamDraft(user_id=me.id, kind=k)
        db.add(row)
    row.data = data
    row.updated_at = datetime.utcnow()
    db.commit()
    return {"ok": True}


@router.delete("/exam-draft")
def teacher_delete_exam_draft(kind: str = "", db: Session = Depends(get_db), me=Depends(get_teacher)):
    from models import ExamDraft
    k = ((kind or "test").strip() or "test")[:40]
    db.query(ExamDraft).filter(ExamDraft.user_id == me.id, ExamDraft.kind == k).delete()
    db.commit()
    return {"ok": True}


@router.get("/exam/{exam_id}/ranking")
def teacher_exam_ranking(exam_id: int, db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    from exam_rankings import staff
    return staff(db, exam_id, teacher=get_teacher_profile(current_user,db).id)


# ===================== TEST (EXAM) dedup — ek test jo multiple batch me diya gaya =====================
def _exam_sig(e):
    """Signature IDENTICAL across the copies of one test in different batches (copy preserves
    subject/class/title/chapter/test_type/total_marks). One card per test instead of per batch.
    copy_group set ho (fresh copy / grouped copy) to wahi grouping decide karta hai -> fresh copy
    ko apna alag card milta hai, chahe title/subject original jaisa hi ho."""
    _cg = getattr(e, "copy_group", None)
    if _cg:
        return "cg:" + str(_cg)
    import re as _r
    cl = _r.sub(r"\D", "", str(getattr(e, "class_name", "") or ""))
    return "|".join([_subj_norm(e.subject or ""), cl,
                     (e.title or "").strip().lower(),
                     (e.chapter or "").strip().lower(),
                     (e.test_type or "").strip().lower(),
                     str(getattr(e, "total_marks", 0) or 0)])


def _exam_group_exams(db, tp, ids_csv):
    """Teacher-owned Exams for the given comma-separated ids (the copies of one test)."""
    try:
        id_list = [int(x) for x in str(ids_csv or "").split(",") if str(x).strip()]
    except Exception:
        id_list = []
    if not id_list:
        return []
    return db.query(Exam).filter(Exam.id.in_(id_list), Exam.teacher_id == tp.id,
                                 Exam.is_active == True).all()


def _exam_batch_meta(db, exams):
    """Distinct batches (by LABEL) a test's copies cover — one entry per batch label, not per copy."""
    from models import Batch
    bmap = {b.id: (b.name or "", getattr(b, "session", "") or "") for b in db.query(Batch).all()}
    out, seen = [], set()
    for e in exams:
        bid = getattr(e, "batch_id", None)
        label = _blabel_from(bid, bmap)
        if label in seen:
            continue
        seen.add(label)
        out.append({"batch_id": bid, "exam_id": e.id, "label": label})
    return out, bmap


@router.get("/exam-group/ranking")
def teacher_exam_group_ranking(ids: str = "", batch: int = 0,
                               db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    from exam_rankings import staff
    return staff(db, ids, batch, teacher=get_teacher_profile(current_user,db).id)


# ================== DPP PACKS (Create / Upload / Results) ==================
def _dpp_download_name(name):
    return re.sub(r'[\x00-\x1f\x7f"\\/]', "-", _hsafe(name))


def _dpp_sig(pk):
    group = _dpp_group_key(pk)
    archived = getattr(pk, "archive_gen_id", None)
    return ("old:%s:" % archived if archived else "") + group


def _dpp_group_key(pk):
    """Signature that is IDENTICAL across the copies of one DPP in different batches
    (copy preserves subject/class/title/chapter/part). Used to show ONE card per DPP with
    all its batches, instead of a separate card per batch.
    copy_group set ho (fresh copy) to wahi grouping decide karta hai -> fresh copy ka alag card."""
    _cg = getattr(pk, "copy_group", None)
    if _cg:
        return "cg:" + str(_cg)
    import re as _r
    cl = _r.sub(r"\D", "", str(getattr(pk, "class_name", "") or ""))
    return "|".join([_subj_norm(pk.subject or ""), cl,
                     (pk.title or "").strip().lower(),
                     (pk.chapter or "").strip().lower(),
                     (pk.part or "").strip().lower()])


def _dpp_is_mcq(text):
    """JS _dppSplitOptions ki MCQ-detection ka Python mirror (sirf boolean). Uppercase/number
    (A)(B)(C).. ya lowercase (a)(b)(c)(d) jo chhote options ho — sub-questions/sub-parts nahi."""
    import re as _re
    t = str(text or "")
    marks = [(m.group(1), m.start(), m.end()) for m in _re.finditer(r"\(\s*([A-Da-d1-4])\s*\)", t)]
    if len(marks) < 3:
        return False
    best = None
    for s in range(len(marks)):
        k0 = marks[s][0]
        is_num = k0 in "1234"
        is_lower = k0 in "abcd"
        base = "1" if is_num else ("a" if is_lower else "A")
        if k0 != base:
            continue
        seq = [marks[s]]
        for j in range(s + 1, len(marks)):
            expected = str(1 + len(seq)) if is_num else chr(ord(base) + len(seq))
            if marks[j][0] == expected:
                seq.append(marks[j])
            else:
                break
        if len(seq) >= 3:
            best = (seq, is_lower)
    if not best:
        return False
    seq, is_lower = best
    opts = []
    for i in range(len(seq)):
        frm = seq[i][2]
        to = seq[i + 1][1] if i + 1 < len(seq) else len(t)
        opts.append(t[frm:to].strip())
    if is_lower:
        if len(seq) < 4:
            return False
        _verb = _re.compile(r"^(define|explain|derive|state|write|find|calculate|prove|describe|give|name|list|draw|show|discuss|mention|what|why|how|when|which|solve)\b", _re.I)
        if any((len(o) > 40 or _re.search(r"[?\n]", o) or _verb.match(o)) for o in opts):
            return False
        if (sum(len(o) for o in opts) / len(opts)) > 24:
            return False
    return True


def _dpp_q_type_rank(q):
    """1 MCQ, 2 fill-in-blanks, 3 true/false, 4 match, 5 very short, 6 short, 7 long."""
    import re as _re
    qt = str((q or {}).get("q") or (q or {}).get("question_text") or "")
    low = qt.lower()
    if _dpp_is_mcq(qt):
        return 1
    if ("fill in the blank" in low) or _re.search(r"_{3,}", qt) or _re.search(r"\.{4,}", qt) or _re.search(r"…{2,}", qt):
        return 2
    if _re.search(r"\btrue\b[\s\S]{0,6}\bfalse\b|\bfalse\b[\s\S]{0,6}\btrue\b|state whether[\s\S]*true|write true or false", low):
        return 3
    if _re.search(r"match the following|match the column|match list|match column", low):
        return 4
    try:
        m = int((q or {}).get("marks") or (q or {}).get("max_marks") or 0)
    except Exception:
        m = 0
    if m >= 4:
        return 7
    if m in (2, 3):
        return 6
    if m == 1:
        return 5
    n = len(qt)
    if n > 220:
        return 7
    if n > 90:
        return 6
    return 5


def _dpp_sort_questions(questions, arrange):
    """arrange=='manual' -> teacher ka order waisa hi. Warna (default/auto, aur purane DPPs jinme
    arrange NULL hai) type-wise STABLE sort: same type ke andar original order bana rehta hai."""
    qs = list(questions or [])
    if str(arrange or "").strip().lower() == "manual":
        return qs
    indexed = list(enumerate(qs))
    indexed.sort(key=lambda p: (_dpp_q_type_rank(p[1]), p[0]))
    return [q for _, q in indexed]


def _dpp_pack_out(db, pk, with_counts=True, qn=None, has_pdf=None):
    # qn = questions ka count. List endpoint ek lightweight batch-query se bhejta hai (heavy JSON
    # blob load kiye bina). None aaye to hi fallback me lazy-load karke count karte hain — warna
    # card par "0 Questions" dikhta tha (questions_n set hi nahi ho raha tha). created DPP ke liye.
    if qn is None:
        try:
            qn = len(pk.questions or [])
        except Exception:
            qn = 0
    qn = int(qn or 0)
    if has_pdf is None:
        has_pdf = bool(getattr(pk, "q_pdf", None))
    out = {"id": pk.id, "subject": pk.subject, "class_name": pk.class_name,
           "chapter": pk.chapter, "part": pk.part, "title": pk.title,
           "medium": pk.medium, "source": pk.source,
           "batch_id": getattr(pk, "batch_id", None),
           "group_key": _dpp_sig(pk),
           "questions_n": qn,
           "has_questions": has_pdf or qn > 0,
           "created_at": datetime.fromisoformat(ist_iso(pk.created_at)).strftime("%d %b %Y") if pk.created_at else None}
    if with_counts:
        _dpp_add_counts(db, [out])
    return out


def _dpp_add_counts(db, cards, *, receipts=True):
    """Fetch card metadata in batches. Never hydrate students' answer files."""
    from models import DppAnswer, DppEvent
    by_id = {card["id"]: card for card in cards}
    ids = list(by_id)
    group_views, group_downloads = {}, {}
    for card in cards:
        key = card.get("group_key") or card["id"]
        group_views.setdefault(key, set())
        group_downloads.setdefault(key, set())
    for offset in range(0, len(ids), 800):
        chunk = ids[offset:offset + 800]
        views = {pid: set() for pid in chunk}
        for pid in chunk:
            by_id[pid].update(submitted=0, checked=0, downloads=0)
            if receipts:
                by_id[pid]["subs"] = []
        for pid, aid, sid, status, submitted_at in (
                db.query(DppAnswer.pack_id, DppAnswer.id, DppAnswer.student_id, DppAnswer.status, DppAnswer.submitted_at)
                .filter(DppAnswer.pack_id.in_(chunk), DppAnswer.status != "staged")
                .order_by(DppAnswer.pack_id, DppAnswer.id)):
            card = by_id[pid]
            card["submitted"] += 1
            if receipts:
                card["subs"].append({"id": aid, "checked": status == "checked",
                                     "revision": submitted_at.isoformat() if submitted_at else ""})
            if status == "checked":
                card["checked"] += 1
            if sid:
                views[pid].add(sid)
        for pid, sid, event in (
                db.query(DppEvent.pack_id, DppEvent.student_id, DppEvent.event)
                .filter(DppEvent.pack_id.in_(chunk), DppEvent.event.in_(("view", "download")))
                .distinct()):
            if not sid:
                continue
            if event == "download":
                group_downloads[by_id[pid].get("group_key") or pid].add(sid)
                by_id[pid]["downloads"] += 1
            else:
                views[pid].add(sid)
        for pid in chunk:
            card = by_id[pid]
            card["views"] = len(views[pid])
            group_views[card.get("group_key") or pid].update(views[pid])
    for card in cards:
        key = card.get("group_key") or card["id"]
        card["group_views"] = len(group_views[key])
        card["group_downloads"] = len(group_downloads[key])


@router.get("/dpp-packs")
def teacher_dpp_packs(db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    from models import DppPack
    tp = _teacher_report_profile(db, current_user)
    # SQL computes both flags so the listing never lazy-loads one PDF per row.
    # An older DB without JSON functions gets a single bulk fallback query.
    dialect = db.get_bind().dialect.name
    if dialect in ("mysql", "mariadb"):
        qcount = func.json_length(DppPack.questions)
    else:
        from sqlalchemy import case
        typeof = func.json_typeof if dialect == "postgresql" else func.json_type
        qcount = case((typeof(DppPack.questions) == "array",
                       func.json_array_length(DppPack.questions)), else_=0)
    query = (db.query(DppPack, func.length(DppPack.q_pdf))
             .options(defer(DppPack.questions), defer(DppPack.q_pdf), defer(DppPack.s_pdf))
             .filter(DppPack.teacher_id == tp.id)
             .order_by(DppPack.created_at.desc(), DppPack.id.desc()))
    try:
        rows = query.add_columns(qcount).all()
    except Exception:
        db.rollback()
        rows = [(pk, size, len(questions or []))
                for pk, size, questions in query.add_columns(DppPack.questions).all()]
    cards = [_dpp_pack_out(db, pk, False, qn=qn or 0, has_pdf=bool(size))
             for pk, size, qn in rows]
    _dpp_add_counts(db, cards)
    return {"packs": cards}


def _dpp_targets(db, data, *, edit=False, original=None):
    """Do not turn a malformed or stale batch selection into global publication."""
    from models import Batch
    values = data.get("batch_ids") if "batch_ids" in data else [data.get("batch_id")]
    if not isinstance(values, list) or not values or (edit and len(values) != 1):
        raise HTTPException(400, "Choose a valid batch.")
    if edit and not original and values[0] in (None, "", "0", 0):
        return [None]
    if any(not re.fullmatch(r"[1-9][0-9]{0,9}", str(v).strip()) for v in values):
        raise HTTPException(400, "Choose at least one valid batch.")
    targets = list(dict.fromkeys(int(v) for v in values))
    active = {b.id for b in db.query(Batch.id, Batch.status, Batch.archived_at).filter(
        Batch.id.in_(targets), Batch.active == True)
        if not b.archived_at and (b.status or "").strip().lower() not in
        ("completed", "archived", "inactive", "draft")}
    if any(v not in active and v != original for v in targets):
        raise HTTPException(400, "A selected batch is unavailable. Refresh and select an active batch.")
    return targets


def _dpp_publication(db, teacher_id, targets, client_key, values, *, lock=True):
    """A publish and its retries share a copy group. A new paper with the same title is separate."""
    import hashlib, uuid
    if not client_key:
        return "dp" + uuid.uuid4().hex, {}
    # Use the existing copy_group column to identify identical requests within the retry window.
    # Serialize retries on one teacher, including the first publish when no pack yet exists.
    request = json.dumps([teacher_id, client_key, sorted(targets), values],
                         ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    prefix = "dp" + hashlib.sha256(request.encode()).hexdigest()[:24]
    from models import DppPack
    if lock:
        if db.get_bind().dialect.name == "sqlite":
            connection = db.connection()
            if not connection.connection.driver_connection.in_transaction:
                connection.exec_driver_sql("BEGIN IMMEDIATE")
        db.query(TeacherProfile.id).filter(TeacherProfile.id == teacher_id).with_for_update().one()
    rows = (db.query(DppPack).options(defer(DppPack.questions), defer(DppPack.q_pdf), defer(DppPack.s_pdf))
            .filter(DppPack.teacher_id == teacher_id, DppPack.copy_group.startswith(prefix),
                    DppPack.batch_id.in_(targets), DppPack.archive_gen_id.is_(None),
                    DppPack.created_at >= datetime.utcnow() - timedelta(seconds=120))
            .order_by(DppPack.id.desc()))
    rows = (rows.with_for_update() if lock else rows).all()
    key = rows[0].copy_group if rows else prefix + uuid.uuid4().hex[:12]
    return key, {p.batch_id: p for p in rows if p.copy_group == key}


def _dpp_validate_questions(questions):
    if not isinstance(questions, list) or not questions:
        raise HTTPException(400, "Add at least one question.")
    for i, q in enumerate(questions, 1):
        if not isinstance(q, dict) or any(not isinstance(q.get(k) or "", str)
                for k in ("q", "q_hi", "model", "model_hi", "image", "alt_image", "model_image")):
            raise HTTPException(400, f"Check the format of question {i}.")
        if not any((q.get(k) or "").strip() for k in ("q", "q_hi", "image")):
            raise HTTPException(400, f"Question {i} is empty.")
        if not any((q.get(k) or "").strip() for k in ("model", "model_hi", "model_image")):
            raise HTTPException(400, f"Add the model answer for question {i}.")


def _dpp_metadata(values):
    limits = {"title": 250, "subject": 120, "chapter": 250, "part": 120, "medium": 20, "class_name": 50}
    for key, limit in limits.items():
        value = values.get(key)
        if value is not None and (not isinstance(value, str) or len(value.strip()) > limit):
            raise HTTPException(400, f"Check {key.replace('_', ' ')}. Use up to {limit} characters.")


@router.post("/dpp-pack/{pid}/copy")
def copy_dpp_to_batch(pid: int, payload: dict = Body(...), background_tasks: BackgroundTasks = None, db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    """DPP ko EK YA ZYADA batch ke liye COPY karo — questions/PDF same, bas naya batch (aur chaaho to
    naya title/chapter/part). Original untouched. Har target batch ke students ko notification jaata
    hai (yehi pehle miss ho raha tha). Multi-batch: Data Entry jaise common subject ek hi baar sabko."""
    import copy as _copy
    from models import DppPack
    tp = get_teacher_profile(current_user, db)
    src = db.query(DppPack).filter(DppPack.id == pid, DppPack.teacher_id == tp.id).first()
    if not src:
        raise HTTPException(404, "DPP not found")
    _dpp_metadata(payload)
    targets = _dpp_targets(db, payload)
    _title = ((payload.get("title") or "").strip() or src.title)
    _chapter = (payload.get("chapter") if payload.get("chapter") is not None else src.chapter)
    _part = (payload.get("part") if payload.get("part") is not None else src.part)
    # fresh=True -> naya copy_group -> alag card, apne submissions (purane batch se merge/compare nahi).
    # fresh=False -> source ka copy_group inherit (ya None) -> purane card me hi merge (current behavior).
    _fresh = bool((payload or {}).get("fresh"))
    if _fresh or (_title, _chapter, _part) != (src.title, src.chapter, src.part) or src.archive_gen_id:
        import uuid as _uuid
        _cg = "cp" + _uuid.uuid4().hex[:18]
    else:
        _cg = getattr(src, "copy_group", None)
        other = (db.query(DppPack).options(defer(DppPack.questions), defer(DppPack.q_pdf), defer(DppPack.s_pdf))
                 .filter(DppPack.teacher_id == tp.id, DppPack.batch_id.in_(targets),
                         DppPack.archive_gen_id.is_(None)).all())
        if any(_dpp_sig(p) == _dpp_sig(src) for p in other):
            raise HTTPException(409, "This DPP is already in a selected batch. Remove it or choose a fresh copy.")
    made = []
    for tb in targets:
        new_pk = DppPack(
            teacher_id=tp.id, subject=src.subject, class_name=(src.class_name or ""),
            chapter=_chapter, part=_part, title=_title,
            medium=src.medium, source=src.source,
            questions=_copy.deepcopy(src.questions) if src.questions else src.questions,
            q_pdf=src.q_pdf, s_pdf=src.s_pdf,   # R2 references — delete DB-only hai, share safe
            batch_id=tb, copy_group=_cg, arrange=src.arrange)
        db.add(new_pk); db.flush()
        made.append(new_pk.id)
    db.commit()
    _cls_src = getattr(src, "class_name", "")
    _tname = current_user.name
    _gender = tp.gender
    for tb in targets:
        if background_tasks is not None:
            try:
                background_tasks.add_task(_bg_notify_new_content, None, tb, src.subject, _tname, "dpp", _cls_src, _gender)
                continue
            except Exception:
                pass
        try:
            _notify_new_content(db, tb, src.subject, _tname, "dpp", class_name=_cls_src, gender=_gender)
        except Exception:
            pass
    return {"ok": True, "ids": made, "count": len(made), "batches": len(targets)}



@router.get("/dpp-packs/{pack_id}/ranking")
def teacher_dpp_ranking(pack_id: int, db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    result = teacher_dpp_group_ranking(str(pack_id), 0, db, current_user)
    result["pack"]["id"] = pack_id
    return result


def _dpp_group_packs(db, tp, ids_csv):
    """Teacher-owned DppPacks for the given comma-separated ids (the copies of one DPP)."""
    from models import DppPack
    try:
        id_list = [int(x) for x in str(ids_csv or "").split(",") if str(x).strip()]
    except Exception:
        id_list = []
    if not id_list:
        return []
    packs = (db.query(DppPack).options(defer(DppPack.questions), defer(DppPack.q_pdf), defer(DppPack.s_pdf))
             .filter(DppPack.id.in_(id_list), DppPack.teacher_id == tp.id).all())
    if len(packs) != len(set(id_list)) or len({_dpp_sig(p) for p in packs}) != 1:
        return []
    by_id = {p.id: p for p in packs}
    return [by_id[i] for i in dict.fromkeys(id_list)]


def _blabel_from(bid, bmap):
    """Batch id -> display label (Name — Session). Duplicate batch records with the SAME
    name+session resolve to the SAME label, so they collapse into one."""
    nm, se = bmap.get(bid, ("", ""))
    lab = nm if not se or (se.lower() in (nm or "").lower()) else (nm + " — " + se)
    return lab or "All students"


def _dpp_batch_meta(db, packs):
    """Distinct batches (by LABEL) a DPP's copies cover — one entry per batch label, not per copy.
    Fixes duplicate rows when the same DPP is copied to a batch more than once, or when duplicate
    batch records share a name+session."""
    from models import Batch
    bids = {p.batch_id for p in packs if p.batch_id}
    bmap = {b.id: (b.name or "", b.session or "") for b in db.query(
        Batch.id, Batch.name, Batch.session).filter(Batch.id.in_(bids))}
    out, seen = [], set()
    for p in packs:
        bid = getattr(p, "batch_id", None)
        label = _blabel_from(bid, bmap)
        if label in seen:
            continue
        seen.add(label)
        out.append({"batch_id": bid, "pack_id": p.id, "label": label})
    return out, bmap


def _dpp_selection(db, packs, batch):
    # Titles/session labels are display data. Same-label batches keep distinct IDs.
    _, bmap = _dpp_batch_meta(db, packs)
    labels = {p.batch_id: _blabel_from(p.batch_id, bmap) if p.batch_id in bmap or not p.batch_id
              else "Batch #%s" % p.batch_id for p in packs}
    from collections import Counter
    counts = Counter(labels.values())
    labels = {bid: (f"{label} · #{bid}" if bid and counts[label] > 1 else label)
              for bid, label in labels.items()}
    meta, seen = [], set()
    for p in packs:
        if p.batch_id not in seen:
            meta.append({"batch_id": p.batch_id or -1, "pack_id": p.id, "label": labels[p.batch_id]})
            seen.add(p.batch_id)
    selected = [p.id for p in packs if not batch or (p.batch_id or -1) == batch]
    return meta, labels, selected


@router.get("/dpp-group/ranking")
def teacher_dpp_group_ranking(ids: str = "", batch: int = 0,
                              db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    """Aggregated ranking across ALL batch-copies of one DPP (earliest submit = rank 1),
    each row tagged with the student's batch. Optional ?batch= narrows to one batch."""
    tp = get_teacher_profile(current_user, db)
    return _dpp_ranking_data(db, _dpp_group_packs(db, tp, ids), batch, _teacher_sees_students(tp, db))


def _dpp_first_entries(ordered_rows):
    """After filtering by batch, keep one podium/list position per student.
    The regular submissions endpoint keeps every sheet for review.
    """
    seen = set()
    ranked = []
    for row in ordered_rows:
        if row.student_id is None or row.student_id in seen:
            continue
        seen.add(row.student_id)
        ranked.append(row)
    return ranked


def _dpp_ranking_data(db, packs, batch, see_phones):
    from models import DppAnswer, StudentProfile, User
    if not packs:
        raise HTTPException(404, "DPP not found")
    bmeta, labels, use_ids = _dpp_selection(db, packs, batch)
    pack_batch = {p.id: p.batch_id for p in packs}
    rows = (db.query(DppAnswer).options(defer(DppAnswer.answer_b64))
            .filter(DppAnswer.pack_id.in_(use_ids), DppAnswer.status != "staged")
            .order_by(DppAnswer.submitted_at.asc(), DppAnswer.id.asc()).all())
    rows = _dpp_first_entries(rows)
    sids = {a.student_id for a in rows}
    name_map, cls_map, ph_map = {}, {}, {}
    if sids:
        from sqlalchemy.orm import load_only
        for sp, nm in (db.query(StudentProfile, User.name)
                       .options(load_only(StudentProfile.id, StudentProfile.class_name,
                                          StudentProfile.class_level, StudentProfile.phone))
                       .join(User, User.id == StudentProfile.user_id)
                       .filter(StudentProfile.id.in_(sids)).all()):
            name_map[sp.id] = nm or ("Student #%d" % sp.id)
            cls_map[sp.id] = (sp.class_level or sp.class_name or "")
            ph_map[sp.id] = (sp.phone or "")
    out = []
    for i, a in enumerate(rows):
        bid = pack_batch.get(a.pack_id)
        blab = labels[bid]
        out.append({"rank": i + 1, "name": name_map.get(a.student_id, "Student #%d" % a.student_id),
                    "student_id": a.student_id, "batch_id": bid, "pack_id": a.pack_id,
                    "checked_at": datetime.fromisoformat(ist_iso(a.checked_at)).strftime("%d %b %Y, %I:%M %p") if a.checked_at else "",
                    "checked_by": a.checked_by or "", "remarks": a.remarks or "",
                    "filename": a.filename or "",
                    "submitted_at": datetime.fromisoformat(ist_iso(a.submitted_at)).strftime("%d %b %Y, %I:%M %p") if a.submitted_at else "",
                    "status": a.status or "submitted",
                    "class_name": cls_map.get(a.student_id, ""), "class_level": cls_map.get(a.student_id, ""),
                    "batch": (blab or "All students"),
                    "phone": (ph_map.get(a.student_id, "") if see_phones else "")})
    rep = packs[0]
    return {"pack": {"title": rep.title or "DPP", "subject": rep.subject or "",
                     "chapter": rep.chapter or "", "part": rep.part or "",
                     "class_name": getattr(rep, "class_name", "") or ""},
            "batches": bmeta, "count": len(out), "rows": out}


@router.get("/dpp-group/answers")
def teacher_dpp_group_answers(ids: str = "", batch: int = 0,
                              db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    """Aggregated submissions across all batch-copies of one DPP, each tagged with its batch.
    Optional ?batch= narrows to one batch."""
    tp = get_teacher_profile(current_user, db)
    return _dpp_answers_data(db, _dpp_group_packs(db, tp, ids), batch)


def _dpp_answers_data(db, packs, batch):
    from models import DppAnswer, StudentProfile, User
    if not packs:
        raise HTTPException(404, "DPP not found")
    bmeta, labels, use_ids = _dpp_selection(db, packs, batch)
    pack_batch = {p.id: p.batch_id for p in packs}
    rows = (db.query(DppAnswer).options(defer(DppAnswer.answer_b64))
            .filter(DppAnswer.pack_id.in_(use_ids), DppAnswer.status != "staged")
            .order_by(DppAnswer.submitted_at.desc(), DppAnswer.id.desc()).all())
    sids = {a.student_id for a in rows}
    name_map, cls_map = {}, {}
    if sids:
        from sqlalchemy.orm import load_only
        for sp, nm in (db.query(StudentProfile, User.name)
                       .options(load_only(StudentProfile.id, StudentProfile.class_name,
                                          StudentProfile.class_level, StudentProfile.phone))
                       .join(User, User.id == StudentProfile.user_id)
                       .filter(StudentProfile.id.in_(sids)).all()):
            name_map[sp.id] = nm or ("Student #%d" % sp.id)
            cls_map[sp.id] = (sp.class_level or sp.class_name or "")
    out = []
    for a in rows:
        bid = pack_batch.get(a.pack_id)
        blab = labels[bid]
        out.append({"id": a.id, "pack_id": a.pack_id, "batch_id": bid,
                    "revision": a.submitted_at.isoformat() if a.submitted_at else "",
                    "student": name_map.get(a.student_id, "Student #%d" % a.student_id),
                    "class_level": cls_map.get(a.student_id, ""), "class_name": cls_map.get(a.student_id, ""),
                    "batch": (blab or "All students"),
                    "filename": a.filename, "status": a.status, "remarks": a.remarks,
                    "allow_resubmit": bool(getattr(a, "allow_resubmit", False)),
                    "submitted_at": datetime.fromisoformat(ist_iso(a.submitted_at)).strftime("%d %b %Y, %I:%M %p") if a.submitted_at else None,
                    "checked_at": datetime.fromisoformat(ist_iso(a.checked_at)).strftime("%d %b %Y") if a.checked_at else None})
    return {"batches": bmeta, "count": len(out), "answers": out}


# ===== DPP TRACK-LIST — kis kis student ne view/download kiya (clickable chips ke liye) =====
@router.get("/dpp-packs/{pack_id}/track-list")
def teacher_dpp_track_list(pack_id: int, event: str = "view", ids: str = "",
                           db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    tp = get_teacher_profile(current_user, db)
    # ids (csv) diye ho to poore group (saari batch copies) ka aggregate — warna single pack.
    packs = _dpp_group_packs(db, tp, ids or str(pack_id))
    return _dpp_tracker_data(db, packs, pack_id, event)


def _dpp_tracker_data(db, packs, pack_id, event):
    from models import DppEvent, StudentProfile, User
    valid = [p.id for p in packs]
    if pack_id not in valid:
        raise HTTPException(404, "DPP pack not found")
    pk = next(p for p in packs if p.id == pack_id)
    ev = (event or "view").lower()
    if ev not in ("view", "download"):
        raise HTTPException(400, "event must be 'view' or 'download'")
    # student_id -> latest timestamp (dedupe across all group packs). View events + submitters.
    latest = {sid: at for sid, at in db.query(DppEvent.student_id, func.max(DppEvent.created_at))
              .filter(DppEvent.pack_id.in_(valid), DppEvent.event == ev)
              .group_by(DppEvent.student_id) if sid}
    if ev == "view":
        from models import DppAnswer
        for sid, at in (db.query(DppAnswer.student_id, func.max(DppAnswer.submitted_at))
                        .filter(DppAnswer.pack_id.in_(valid), DppAnswer.status != "staged")
                        .group_by(DppAnswer.student_id)):
            if sid and (not latest.get(sid) or (at and at > latest[sid])):
                latest[sid] = at
    names = {sid: name for sid, name in db.query(StudentProfile.id, User.name)
             .join(User, User.id == StudentProfile.user_id)
             .filter(StudentProfile.id.in_(list(latest)))}
    ordered = sorted(latest.items(), key=lambda kv: (kv[1] is not None, kv[1]), reverse=True)
    out = [{"name": names.get(sid) or f"Student #{sid}",
            "at": (datetime.fromisoformat(ist_iso(ts)).strftime("%d %b %Y, %I:%M %p") if ts else "")} for sid, ts in ordered]
    return {"pack": {"id": pk.id, "title": pk.title or "DPP"},
            "event": ev, "count": len(out), "rows": out}


def _dpp_build_pdf(db, pk, kind="q", med=None):
    """Created pack se on-demand premium PDF (language select ke saath).
    kind=q -> questions paper (no answers), kind=s -> solutions paper."""
    from types import SimpleNamespace as _NS
    import base64 as _b64
    import exam_pdf
    tname = ""
    tphoto = None
    try:
        from models import TeacherProfile as _TP
        _tp = db.query(_TP).filter(_TP.id == pk.teacher_id).first()
        tname = _tp.user.name if _tp and _tp.user else "Teacher"
        tphoto = _tp.photo_b64 if _tp else None
    except Exception:
        tname = "Teacher"
    med = (med or pk.medium or "english").lower().replace("bilingual", "both")
    med = "both" if med.startswith("bo") else ("hindi" if med.startswith("hin") else "english")
    ex = _NS(teacher_name=tname, teacher_photo_b64=tphoto, title=pk.title, subject=pk.subject,
             chapter=pk.chapter, part=pk.part, class_name=(pk.class_name or ""), test_type="DPP",
             duration_mins=None, total_marks=None)
    # Hindi/both maanga aur q_hi/model_hi missing -> ON-DEMAND translate (subject-aware, Gemini)
    # + wapas pack me cache karo (agli baar free + instant). Fail ho to English fallback (jaisa tha).
    if med in ("hindi", "both"):
        _changed = False
        for q in (pk.questions or []):
            _need_q = not (q.get("q_hi") or "").strip()
            _need_m = (kind == "s") and not (q.get("model_hi") or "").strip() and (q.get("model") or "").strip()
            if not (_need_q or _need_m):
                continue
            try:
                tr = grading.translate_question_to_hindi(
                    q.get("q") or "", q.get("model") or "", None, pk.subject or "")
            except Exception:
                tr = None
            if not tr:
                continue
            tr = _fix_tr(tr)
            if _need_q and tr.get("question"):
                q["q_hi"] = tr["question"]; _changed = True
            if _need_m and tr.get("answer"):
                q["model_hi"] = tr["answer"]; _changed = True
        if _changed:
            try:
                from sqlalchemy.orm.attributes import flag_modified
                flag_modified(pk, "questions")
                db.commit()
            except Exception:
                db.rollback()
    qobjs = []
    for i, q in enumerate(_dpp_sort_questions(pk.questions, getattr(pk, "arrange", None)), 1):
        base = dict(q_no=i, question_text=q.get("q") or q.get("q_hi"), max_marks=q.get("marks"),
                    options=None, correct_option=None, image_b64=_r2img(q.get("image")),
                    alt_image_b64=_r2img(q.get("alt_image")), question_text_hi=q.get("q_hi"),
                    options_hi=None, explanation=None, explanation_hi=None)
        if kind == "s":
            qobjs.append(_NS(**base, model_answer=q.get("model") or q.get("model_hi"),
                             model_answer_hi=q.get("model_hi"),
                             model_answer_image=_r2img(q.get("model_image"))))
        else:
            qobjs.append(_NS(**base, model_answer=None, model_answer_hi=None,
                             model_answer_image=None))
    # professional gold-band DPP layout (question paper / solutions)
    return _b64.b64encode(exam_pdf.build_dpp_pdf(ex, qobjs, med, kind)).decode()


@router.get("/dpp-packs/{pack_id}/pdf")
def teacher_dpp_pdf(pack_id: int, kind: str = "q", medium: str = "",
                    db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    """View/Download ke liye: created DPP -> language ke saath fresh premium PDF;
    uploaded DPP -> stored file (language ignore)."""
    from models import DppPack
    tp = get_teacher_profile(current_user, db)
    # Uploads are optimized when saved. Read only the requested original after ownership checks.
    pk = (db.query(DppPack).options(defer(DppPack.q_pdf), defer(DppPack.s_pdf), defer(DppPack.questions))
          .filter(DppPack.id == pack_id, DppPack.teacher_id == tp.id).first())
    if not pk:
        raise HTTPException(status_code=404, detail="DPP not found")
    if kind not in ("q", "s"):
        raise HTTPException(400, "Choose questions or solutions.")
    blob = None
    if pk.source == "created" and pk.questions:
        try:
            blob = _dpp_build_pdf(db, pk, kind, medium or pk.medium)
            # Cache: agli baar instant (default medium wala hi store karo)
            try:
                med_l = (medium or pk.medium or "").lower()
                if not med_l.startswith("hin") or (pk.medium or "").lower().startswith("hin"):
                    if kind == "s":
                        pk.s_pdf = pk.s_pdf or blob
                    else:
                        pk.q_pdf = pk.q_pdf or blob
                    db.commit()
            except Exception:
                db.rollback()
        except Exception:
            blob = (pk.q_pdf if kind == "q" else pk.s_pdf)
    else:
        blob = (pk.q_pdf if kind == "q" else pk.s_pdf)
    if not blob:
        raise HTTPException(status_code=404, detail="File not available")
    selected_medium = (medium or pk.medium or "").lower()
    med = "both" if selected_medium.startswith(("bo", "bi")) else ("hindi" if selected_medium.startswith("hin") else "english")
    fname = (pk.title or "DPP").replace("/", "-") + \
        ("-solutions" if kind == "s" else "-questions") + "-" + med + ".pdf"
    # BULLETPROOF: viewer fetch() se load karta hai -> same-origin stream (CDN redirect/CORS se azaad)
    return __import__("r2_storage").proxy_response(blob, "application/pdf", _dpp_download_name(fname), False, sniff=True, force_proxy=True)


@router.post("/dpp-packs/create")
def teacher_dpp_create(data: dict, db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    """Editor se bana DPP — har question ka model answer MANDATORY;
    questions paper (no answers) + solutions paper (with answers) dono PDFs generate."""
    from models import DppPack
    tp = get_teacher_profile(current_user, db)
    _dpp_metadata(data)
    subject = (data.get("subject") or "").strip()
    chapter = (data.get("chapter") or "").strip()
    part = (data.get("part") or "").strip()
    title = (data.get("title") or "").strip() or ("DPP - " + (part or chapter or subject))
    medium = (data.get("medium") or "English").strip()
    questions = data.get("questions") or []
    _arr = str(data.get("arrange") or "").strip().lower()
    arrange = "manual" if _arr == "manual" else ("auto" if _arr == "auto" else None)
    if not subject:
        raise HTTPException(status_code=400, detail="Subject is required")
    _dpp_validate_questions(questions)
    if _SR is not None:
        subject = _SR.canon_display(subject, data.get("class_name"))
    _dpp_metadata({"title": title, "subject": subject})
    targets = _dpp_targets(db, data)
    class_name = (data.get("class_name") or "").strip()
    group, existing = _dpp_publication(db, tp.id, targets, data.get("client_key"),
        [title, subject, class_name, medium, chapter, part, arrange, questions])
    made = []
    for bid in targets:
        if bid in existing:
            made.append((existing[bid], bid))
            continue
        pk = DppPack(teacher_id=tp.id, subject=subject, class_name=class_name, copy_group=group,
                     chapter=chapter, part=part, title=title, medium=medium,
                     source="created", questions=questions, batch_id=bid, arrange=arrange)
        db.add(pk)
        made.append((pk, bid))
    db.commit()
    for pk, bid in made:
        if bid not in existing:
            try:
                _notify_new_content(db, bid, subject, current_user.name, "dpp", class_name=class_name, gender=tp.gender)
            except Exception:
                db.rollback()
    first = made[0][0]
    return {"ok": True, "pack": _dpp_pack_out(db, first, False),
            "duplicate": len(existing) == len(made), "batches": len(made)}


@router.patch("/dpp-packs/{pack_id}")
def teacher_dpp_update(pack_id: int, data: dict = Body(...), db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    """Editor se bana DPP (source='created') edit karo — title/subject/chapter/part/
    medium/class update + questions poora replace. Uploaded (PDF) DPP builder me edit
    nahi hote. Har question ka model answer yahan bhi MANDATORY (create jaisa)."""
    from models import DppPack
    tp = get_teacher_profile(current_user, db)
    pk = db.query(DppPack).filter(DppPack.id == pack_id, DppPack.teacher_id == tp.id).first()
    if not pk:
        raise HTTPException(status_code=404, detail="DPP not found")
    if (pk.source or "created") != "created":
        raise HTTPException(status_code=400, detail="Uploaded DPPs can't be edited here — delete and upload again.")
    _dpp_metadata(data)
    old_batch = pk.batch_id
    original = (pk.subject, pk.class_name, pk.title, pk.chapter or "", pk.part or "")
    questions = data.get("questions") or []
    _dpp_validate_questions(questions)
    subject = (data.get("subject") or pk.subject or "").strip()
    if _SR is not None and subject:
        subject = _SR.canon_display(subject, data.get("class_name") or pk.class_name)
    if subject:
        pk.subject = subject
    if data.get("class_name") is not None:
        pk.class_name = (data.get("class_name") or "").strip()
    if data.get("chapter") is not None:
        pk.chapter = (data.get("chapter") or "").strip()
    if data.get("part") is not None:
        pk.part = (data.get("part") or "").strip()
    if (data.get("title") or "").strip():
        pk.title = (data.get("title") or "").strip()
    if (data.get("medium") or "").strip():
        pk.medium = (data.get("medium") or "").strip()
    if "arrange" in data:                                      # edit pe arrangement preference bhi update
        _arr = str(data.get("arrange") or "").strip().lower()
        pk.arrange = "manual" if _arr == "manual" else ("auto" if _arr == "auto" else None)
    if "batch_id" in data:                                     # edit pe batch re-target
        pk.batch_id = _dpp_targets(db, {"batch_id": data.get("batch_id")}, edit=True, original=pk.batch_id)[0]
    if original != (pk.subject, pk.class_name, pk.title, pk.chapter or "", pk.part or "") and pk.copy_group:
        import uuid
        pk.copy_group = "dp" + uuid.uuid4().hex
    pk.questions = questions
    # Stored PDFs are stale after an edit — clear so they rebuild lazily on next view/download.
    for _attr in ("q_pdf", "s_pdf", "q_pdf_hi", "s_pdf_hi"):
        if hasattr(pk, _attr):
            try:
                setattr(pk, _attr, None)
            except Exception:
                pass
    db.add(pk); db.commit(); db.refresh(pk)
    if pk.batch_id and pk.batch_id != old_batch:
        _notify_new_content(db, pk.batch_id, pk.subject, current_user.name, "dpp",
                            class_name=pk.class_name, gender=tp.gender)
    return {"ok": True, "pack": _dpp_pack_out(db, pk, False)}


@router.post("/dpp-pack/{pack_id}/retarget")
def dpp_retarget(pack_id: int, payload: dict = Body(...), db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    """Update a DPP's batch (and optionally title / chapter / part) WITHOUT touching its
    questions or PDFs. Works for UPLOADED (PDF) DPPs too, so a teacher can fix the batch
    after uploading. Notifies the (new) batch's students if the batch changed."""
    from models import DppPack
    tp = get_teacher_profile(current_user, db)
    pk = db.query(DppPack).filter(DppPack.id == pack_id, DppPack.teacher_id == tp.id).first()
    if not pk:
        raise HTTPException(404, "DPP not found")
    _dpp_metadata(payload)
    original = (pk.title, pk.chapter or "", pk.part or "")
    old_batch = getattr(pk, "batch_id", None)
    if "batch_id" in payload:
        pk.batch_id = _dpp_targets(db, {"batch_id": payload.get("batch_id")}, edit=True, original=old_batch)[0]
    if (payload.get("title") or "").strip():
        pk.title = (payload.get("title") or "").strip()
    if payload.get("chapter") is not None:
        pk.chapter = (payload.get("chapter") or "").strip()
    if payload.get("part") is not None:
        pk.part = (payload.get("part") or "").strip() or None
    if original != (pk.title, pk.chapter or "", pk.part or "") and pk.copy_group:
        import uuid
        pk.copy_group = "dp" + uuid.uuid4().hex
    db.add(pk); db.commit(); db.refresh(pk)
    new_batch = getattr(pk, "batch_id", None)
    if new_batch and new_batch != old_batch:
        try:
            _notify_new_content(db, new_batch, pk.subject, current_user.name, "dpp",
                                class_name=getattr(pk, "class_name", ""), gender=tp.gender)
        except Exception:
            pass
    return {"ok": True, "pack": _dpp_pack_out(db, pk, False)}


def _compress_pdf(pdf_bytes):
    """Uploaded PDF ko chhota karo (lossless optimize) — download fast + server load kam,
    quality bilkul same. fitz (PyMuPDF) na ho ya fail ho to file as-is (kabhi crash nahi)."""
    try:
        if not pdf_bytes or len(pdf_bytes) < 60000:   # chhoti file ko chhedne ki zaroorat nahi
            return pdf_bytes
        import fitz
        doc = fitz.open(stream=pdf_bytes, filetype="pdf")
        out = doc.tobytes(garbage=4, deflate=True, deflate_images=True,
                          deflate_fonts=True, clean=True)
        doc.close()
        if out and 0 < len(out) < len(pdf_bytes):
            return out
    except Exception:
        pass
    return pdf_bytes


@router.post("/dpp-packs/upload")
async def teacher_dpp_upload(subject: str = Form(...), chapter: str = Form(""), part: str = Form(""),
                             title: str = Form(""), medium: str = Form("English"),
                             class_name: str = Form(""), batch_ids: str = Form(""),
                             q_pdf: UploadFile = File(...), s_pdf: UploadFile = File(...),
                             client_key: str = Form(""),
                             db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    """Ready-made DPP upload — questions PDF + solutions PDF dono MANDATORY. batch_ids (comma-sep,
    khaali = global) — multi-batch: har chune batch ke liye alag DPP (same PDF share, safe)."""
    from models import DppPack
    tp = get_teacher_profile(current_user, db)
    subject = subject.strip()
    if not subject:
        raise HTTPException(400, "Choose a subject.")
    targets = _dpp_targets(db, {"batch_ids": batch_ids.split(",")})
    if _SR is not None:
        subject = _SR.canon_display(subject, class_name)
    _title = title.strip() or "DPP - " + (part.strip() or chapter.strip() or subject)
    _dpp_metadata({"subject": subject, "class_name": class_name, "chapter": chapter, "part": part,
                   "medium": medium, "title": _title})
    import hashlib
    pdfs = []
    for label, file in (("Questions", q_pdf), ("Solutions", s_pdf)):
        raw = await file.read()
        if b"%PDF-" not in raw[:1024] or b"%%EOF" not in raw[-65536:]:
            raise HTTPException(400, f"{label} must be a complete PDF file.")
        pdfs.append(raw)
    if pdfs[0] == pdfs[1]:
        raise HTTPException(400, "Questions and solutions are identical. Choose the two separate PDFs.")
    # Retry after a lost HTTP response must not write another pair of files.
    signature = [_title, subject, class_name, chapter, part, medium,
                 [hashlib.sha256(b).hexdigest() for b in pdfs]]
    if client_key:
        _, existing = _dpp_publication(db, tp.id, targets, client_key, signature, lock=False)
        if len(existing) == len(targets):
            return {"ok": True, "pack": _dpp_pack_out(db, existing[targets[0]], False, qn=0, has_pdf=True),
                    "duplicate": True, "batches": len(targets)}
    # File storage and compression run before acquiring a publication lock.
    keys = []
    storage = __import__("r2_storage")
    for name, raw in zip(("q.pdf", "s.pdf"), pdfs):
        stored = storage.store_file_value(storage.new_key("dpp-pdf", name), _compress_pdf(raw), "application/pdf")
        if not storage.object_ok(stored):
            raise HTTPException(503, "The PDF could not be verified. Please retry.")
        keys.append(stored)
    group, existing = _dpp_publication(db, tp.id, targets, client_key, signature)
    made = []
    for bid in targets:
        if bid in existing:
            made.append((existing[bid], bid))
            continue
        pk = DppPack(teacher_id=tp.id, subject=subject, class_name=class_name.strip(), copy_group=group,
                     chapter=chapter.strip(), part=part.strip(), title=_title,
                     medium=medium.strip(), source="uploaded", questions=[],
                     q_pdf=keys[0], s_pdf=keys[1], batch_id=bid)
        db.add(pk)
        made.append((pk, bid))
    db.commit()
    for pk, bid in made:
        if bid not in existing:
            try:
                _notify_new_content(db, bid, subject, current_user.name, "dpp", class_name=class_name, gender=tp.gender)
            except Exception:
                db.rollback()
    first = made[0][0]
    return {"ok": True, "pack": _dpp_pack_out(db, first, False),
            "duplicate": len(existing) == len(made), "batches": len(made)}


@router.get("/dpp-packs/{pack_id}/questions")
def teacher_dpp_questions(pack_id: int, db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    """Panel view ke liye pack ke questions — model answers SAHIT (teacher ka apna pack)."""
    from models import DppPack
    tp = get_teacher_profile(current_user, db)
    from models import DppAnswer
    match = (db.query(DppPack, func.length(DppPack.s_pdf)).options(defer(DppPack.q_pdf), defer(DppPack.s_pdf))
             .filter(DppPack.id == pack_id, DppPack.teacher_id == tp.id).first())
    if not match:
        raise HTTPException(status_code=404, detail="DPP not found")
    pk, solution_size = match
    counts = dict(db.query(DppAnswer.status, func.count(DppAnswer.id)).filter(
        DppAnswer.pack_id == pack_id, DppAnswer.status != "staged").group_by(DppAnswer.status).all())
    qs = []
    for i, q in enumerate(_dpp_sort_questions(pk.questions, getattr(pk, "arrange", None)), 1):
        qs.append({"qno": i, "q": q.get("q") or "", "q_hi": q.get("q_hi") or "",
                   "image": q.get("image"), "alt_image": q.get("alt_image"),
                   "model": q.get("model") or "", "model_hi": q.get("model_hi") or "",
                   "model_image": q.get("model_image")})
    tname = ""
    tph = False
    try:
        tname = tp.user.name if tp and tp.user else ""
        tph = bool(db.query(TeacherProfile.photo_b64 != "").filter(TeacherProfile.id == tp.id).scalar())
    except Exception:
        pass
    return {"id": pk.id, "title": pk.title, "subject": pk.subject, "chapter": pk.chapter,
            "part": pk.part, "medium": pk.medium, "source": pk.source, "teacher": tname,
            "teacher_id": tp.id, "has_teacher_photo": tph,
            "batch_id": getattr(pk, "batch_id", None), "arrange": pk.arrange,
            "submitted": sum(counts.values()), "checked": counts.get("checked", 0),
            "class_name": pk.class_name, "has_solution": bool(solution_size) or any(
                (q.get("model") or q.get("model_hi") or q.get("model_image")) for q in (pk.questions or [])),
            "questions": qs}


@router.get("/dpp-pack-questions-any/{pack_id}")
def admin_dpp_questions_any(pack_id: int, db: Session = Depends(get_db), _=Depends(get_admin)):
    """Admin: fetch ANY DPP pack's structured questions (not filtered by teacher_id) so the
    admin panel can build the SAME browser-rendered, Hindi-safe PDF the teacher portal uses.
    Same JSON shape as /dpp-packs/{id}/questions."""
    from models import DppPack
    # This legacy admin URL lives outside /api/admin, so enforce the same grants as the file.
    from admin_routes import _require_any, admin_allowed_sections
    _require_any(admin_allowed_sections(_), "material", "dpptracker")
    match = (db.query(DppPack, DppPack.s_pdf != "").options(defer(DppPack.q_pdf), defer(DppPack.s_pdf))
             .filter(DppPack.id == pack_id).first())
    if not match:
        raise HTTPException(status_code=404, detail="DPP not found")
    pk, has_solution = match
    qs = []
    for i, q in enumerate(_dpp_sort_questions(pk.questions, getattr(pk, "arrange", None)), 1):
        qs.append({"qno": i, "q": q.get("q") or "", "q_hi": q.get("q_hi") or "",
                   "image": q.get("image"), "alt_image": q.get("alt_image"),
                   "model": q.get("model") or "", "model_hi": q.get("model_hi") or "",
                   "model_image": q.get("model_image")})
    tname = ""
    tph = False
    try:
        teacher = (db.query(User.name, TeacherProfile.photo_b64 != "")
                   .select_from(TeacherProfile).outerjoin(User, User.id == TeacherProfile.user_id)
                   .filter(TeacherProfile.id == pk.teacher_id).first())
        if teacher:
            tname, tph = teacher[0] or "", bool(teacher[1])
    except Exception:
        pass
    return {"id": pk.id, "title": pk.title, "subject": pk.subject, "chapter": pk.chapter,
            "part": pk.part, "medium": pk.medium, "source": pk.source, "teacher": tname,
            "teacher_id": pk.teacher_id, "has_teacher_photo": tph,
            "class_name": pk.class_name, "has_solution": bool(has_solution) or any(
                (q.get("model") or q.get("model_hi") or q.get("model_image")) for q in (pk.questions or [])),
            "questions": qs}


@router.get("/dpp-packs/{pack_id}/answers")
def teacher_dpp_answers(pack_id: int, db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    from models import DppPack
    details = teacher_dpp_group_answers(str(pack_id), 0, db, current_user)
    pk = db.query(DppPack).options(defer(DppPack.q_pdf), defer(DppPack.s_pdf)).filter(
        DppPack.id == pack_id).first()
    has_pdf = db.query(func.length(DppPack.q_pdf)).filter(DppPack.id == pack_id).scalar()
    details["pack"] = _dpp_pack_out(db, pk, False, has_pdf=bool(has_pdf))
    return details


def _dpp_teacher_answer(db, teacher_id, answer_id, *, pack_id=None, write=None):
    """Only submitted work on a teacher's own packs can be viewed or checked."""
    from models import DppAnswer, DppPack
    query = db.query(DppAnswer).join(DppPack, DppPack.id == DppAnswer.pack_id).filter(
        DppPack.teacher_id == teacher_id, DppAnswer.id == answer_id, DppAnswer.status != "staged")
    if pack_id is not None:
        query = query.filter(DppAnswer.pack_id == pack_id)
    if write is not None:
        query = query.options(defer(DppAnswer.answer_b64)).with_for_update()
    answer = query.first()
    if not answer:
        raise HTTPException(404, "Submission not found")
    revision = answer.submitted_at.isoformat() if answer.submitted_at else ""
    if write is not None and "revision" in write and write["revision"] != revision:
        raise HTTPException(409, "The student uploaded a new answer. Please reopen the submission.")
    return answer


@router.post("/dpp-packs/{pack_id}/answers/{answer_id}/allow-resubmit")
def teacher_dpp_allow_resubmit(pack_id: int, answer_id: int, data: dict = Body(...),
                               db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    """Teacher kisi student ka re-submit ON/OFF kare — ON pe student ko dobara
    'Re-submit' option dikhta hai; wo ek baar use hote hi apne aap OFF ho jata hai."""
    tp = get_teacher_profile(current_user, db)
    a = _dpp_teacher_answer(db, tp.id, answer_id, pack_id=pack_id, write=data)
    allow = data.get("allow", True)
    if not isinstance(allow, bool):
        raise HTTPException(400, "Choose whether to allow a re-upload.")
    a.allow_resubmit = allow
    db.commit()
    return {"ok": True, "allow_resubmit": a.allow_resubmit}


@router.get("/dpp-answers/{answer_id}/diag")
def teacher_dpp_answer_diag(answer_id: int, db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    """Kyun nahi khul raha — exact reason. Viewer fail hone par ye call karke teacher ko saaf
    message dikhata hai (object missing / corrupt / R2 read error) aur 'Allow Re-submit' ka raasta."""
    tp = get_teacher_profile(current_user, db)
    a = _dpp_teacher_answer(db, tp.id, answer_id)
    R2 = __import__("r2_storage")
    v = a.answer_b64 or ""
    info = {"answer_id": a.id, "filename": a.filename or "", "stored_len": len(v),
            "kind": ("empty" if not v else ("url" if v.startswith("http") else "inline")),
            "stored_prefix": v[:80]}
    if not v:
        info.update(ok=False, reason="empty",
                    msg="Is submission ki file blank hai (upload theek se save nahi hua). Student ko re-submit karne ko bolein.")
        return info
    try:
        data = R2._resolve_bytes(v)
    except Exception as e:
        data = None
        info["exc"] = str(e)[:200]
    if not data:
        info.update(ok=False, reason="unresolved",
                    msg="File storage se ye file retrieve nahi ho pa rahi (R2 object missing/pahunch ke bahar). Student ko re-submit karne ko bolein; baaki students theek hain to ye sirf isi file ka issue hai.")
        return info
    info["resolved_bytes"] = len(data)
    info["magic"] = data[:8].hex()
    is_pdf = data[:4] == b"%PDF"
    is_img = (data[:3] == b"\xff\xd8\xff" or data[:8].startswith(b"\x89PNG")
              or (data[:4] == b"RIFF" and b"WEBP" in data[:16]) or data[:6] in (b"GIF87a", b"GIF89a"))
    info["is_pdf"] = is_pdf
    info["is_image"] = bool(is_img)
    info["looks_error"] = R2._looks_like_error(data)
    if R2._looks_like_error(data):
        info.update(ok=False, reason="error_page",
                    msg="File ki jagah storage error-page aa raha hai. Student ko re-submit karne ko bolein.")
    elif not (is_pdf or is_img):
        info.update(ok=False, reason="corrupt",
                    msg="File ka format padha nahi ja raha (corrupt/adhoora upload). Student ko re-submit karne ko bolein.")
    else:
        info.update(ok=True, reason="ok",
                    msg="File theek hai — agar viewer me nahi khuli to ek baar refresh/retry karein.")
    return info


@router.get("/dpp-answers/{answer_id}/file")
def teacher_dpp_answer_file(answer_id: int, inline: int = 0, db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    tp = get_teacher_profile(current_user, db)
    a = _dpp_teacher_answer(db, tp.id, answer_id)
    if not a or not a.answer_b64:
        raise HTTPException(status_code=404, detail="File not found")
    # inline=1 -> serve inline so the in-app viewer can STREAM it (fast first page);
    # default (attachment) keeps the existing download button working unchanged.
    # force_proxy=True (BULLETPROOF): answer-sheet ko HAMESHA server se same-origin stream karo,
    # CDN pe 302 redirect NAHI. Wajah: viewer PDF ko fetch() se load karta hai — cross-origin CDN
    # (r2.dev/custom domain) pe CORS headers nahi hote -> fetch block -> "Could not load the PDF",
    # aur error-page .pdf ban ke corrupt download. Proxy+sniff se: same-origin (CORS issue khatam),
    # authenticated R2 read (rate-limit/public-access se azaad), magic-byte validate (error-page
    # kabhi serve nahi), sahi content-type. Kabhi fail/corrupt nahi, 1-2 ghante baad bhi nahi.
    return __import__("r2_storage").proxy_response(a.answer_b64, "application/pdf", _dpp_download_name(a.filename or "dpp-answer.pdf"), (inline == 0), sniff=True, force_proxy=True)


@router.delete("/dpp-packs/{pack_id}")
def delete_dpp_pack(pack_id: int, db: Session = Depends(get_db), user=Depends(get_teacher)):
    """Teacher apni banaayi/upload ki gayi DPP delete kar sake — saari
    submissions bhi saath hat jati hain."""
    from models import DppPack, DppAnswer, DppEvent, DppChunk
    tp = db.query(TeacherProfile).filter(TeacherProfile.user_id == user.id).first()
    pk = db.query(DppPack).get(pack_id)
    if not pk or not tp or pk.teacher_id != tp.id:
        raise HTTPException(status_code=404, detail="DPP not found")
    # v155: saare child rows pehle hatao warna FK constraint (dpp_events/dpp_chunks
    # /dpp_answers -> dpp_packs) delete ko block karti hai.
    db.query(DppAnswer).filter(DppAnswer.pack_id == pack_id).delete(synchronize_session=False)
    db.query(DppEvent).filter(DppEvent.pack_id == pack_id).delete(synchronize_session=False)
    db.query(DppChunk).filter(DppChunk.pack_id == pack_id).delete(synchronize_session=False)
    db.delete(pk)
    db.commit()
    return {"message": "DPP deleted"}


@router.get("/dpp-packs/{pack_id}/file")
def teacher_dpp_pack_file(pack_id: int, kind: str = "q", db: Session = Depends(get_db),
                          current_user=Depends(get_teacher)):
    from models import DppPack
    tp = get_teacher_profile(current_user, db)
    # Uploads are optimized when saved. Read only the requested original after ownership checks.
    pk = (db.query(DppPack).options(defer(DppPack.q_pdf), defer(DppPack.s_pdf), defer(DppPack.questions))
          .filter(DppPack.id == pack_id, DppPack.teacher_id == tp.id).first())
    if not pk:
        raise HTTPException(status_code=404, detail="DPP not found")
    if kind not in ("q", "s"):
        raise HTTPException(400, "Choose questions or solutions.")
    blob = None
    if pk.source == "created" and pk.questions:
        # created pack: FRESH premium PDF (naya format + teacher photo) — cache sirf fallback
        try:
            blob = _dpp_build_pdf(db, pk, kind, pk.medium)
        except Exception:
            blob = None
    if not blob:
        blob = pk.s_pdf if kind == "s" else pk.q_pdf
    if not blob:
        raise HTTPException(status_code=404, detail="File not generated")
    fname = (pk.title or "DPP").replace("/", "-") + ("-solutions.pdf" if kind == "s" else "-questions.pdf")
    # BULLETPROOF: viewer fetch() se load karta hai -> hamesha same-origin stream (CDN redirect nahi,
    # CORS/rate-limit se azaad). sniff se content-type asal bytes se.
    return __import__("r2_storage").proxy_response(blob, "application/pdf", _dpp_download_name(fname), True, sniff=True, force_proxy=True)


@router.post("/dpp-answers/{answer_id}/check")
def teacher_dpp_check(answer_id: int, data: dict, db: Session = Depends(get_db),
                      current_user=Depends(get_teacher)):
    """Marks nahi — sirf Checked + Remarks. Student ko notification teacher ke naam se."""
    import datetime as _dt
    from models import DppPack, Notification, StudentProfile
    tp = get_teacher_profile(current_user, db)
    a = _dpp_teacher_answer(db, tp.id, answer_id, write=data)
    remarks = data.get("remarks") or ""
    if not isinstance(remarks, str):
        raise HTTPException(400, "Enter text for your feedback.")
    if a.status == "checked" and (a.remarks or "") == remarks.strip():
        return {"ok": True, "status": "checked"}
    pk = db.query(DppPack.title).filter(DppPack.id == a.pack_id).first()
    tname = tp.user.name if tp.user else "Teacher"
    a.status = "checked"
    a.remarks = remarks.strip()
    a.checked_by = tname[:120]
    a.checked_at = _dt.datetime.utcnow()
    sp = db.query(StudentProfile.user_id).filter(StudentProfile.id == a.student_id).first()
    if sp and sp.user_id:
        msg = tname + " checked your DPP \"" + ((pk.title or "DPP") if pk else "DPP") + "\"."
        if a.remarks:
            msg += " Remarks: " + a.remarks
        db.add(Notification(user_id=sp.user_id, title=("DPP Checked - " + tname)[:200], message=msg))
    db.commit()
    return {"ok": True, "status": "checked"}


def _teacher_directory_scope(user, db):
    """These reads only require current subject ownership. Skip credentials and photos."""
    t = TeacherProfile
    row = db.query(t.id, t.subjects, t.subject_classes).filter(t.user_id == user.id).first()
    if row is None:
        raise HTTPException(status_code=404, detail="Teacher profile not found")
    return row


def _directory_students(db, *columns):
    """Only active student accounts can appear in a teacher roster or receive notices."""
    from models import StudentProfile as S
    return (db.query(S.id, S.class_level, S.class_name, S.subjects, *columns).select_from(S)
            .join(User, User.id == S.user_id)
            .filter(User.role == "student", User.is_active.is_(True),
                    (S.blocked.is_(False) | S.blocked.is_(None))))


def _assignment_subject(cat, item):
    """Reject contradictory or unsupported teacher assignments instead of widening them."""
    from subject_identity import normalize_class
    if isinstance(item, str):
        return cat.resolve(item, "")
    if not isinstance(item, dict):
        return None
    raw = str(item.get("class") or item.get("class_level") or item.get("class_name") or "").strip()
    cls = normalize_class(raw)
    if raw and not cls:
        return None
    name = item.get("subject") or item.get("name") or ""
    code = item.get("code") or item.get("subject_code") or ""
    if not isinstance(name, str):
        return None
    if code:
        target = cat.resolve({"name": name, "code": code}, cls)
        if not target or str(code).strip() != target["code"]:
            return None
        return target
    return cat.resolve(name, cls)


def _teacher_directory_matcher(tp, db):
    """Use the same authorised class/code pairs on cards, lists, profiles and notices.
    Flat assignments can be recovered only when their class is unambiguous.
    Never fall back to flat names when the teacher has explicit assignments.
    """
    from subject_identity import catalog
    from functools import lru_cache
    cat = catalog(db)
    entries = tp.subject_classes or tp.subjects or []
    if not isinstance(entries, (tuple, list)):
        entries = []
    owned = set()
    for item in entries:
        course = _assignment_subject(cat, item)
        if course:
            owned.add((course["class"], course["code"]))

    def resolve(values, level, class_name):
        level, courses, _ = cat.enrolled(values, level, class_name)
        return level, [c for c in courses if (level, c["code"]) in owned]

    @lru_cache(maxsize=2048)
    def repeated(values, level, class_name):
        return resolve(list(values), level, class_name)

    def match(sp):
        if not owned or not sp.subjects:
            return "", []
        vals = sp.subjects
        level = getattr(sp, "class_level", None)
        class_name = getattr(sp, "class_name", None)
        if isinstance(vals, list) and all(isinstance(v, str) for v in vals):
            return repeated(tuple(vals), level, class_name)
        return resolve(vals, level, class_name)

    match.owned = owned
    match.catalog = cat
    return match


@router.get("/student-counts")
def teacher_student_counts(db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    tp = _teacher_directory_scope(current_user, db)
    if not _teacher_sees_students(tp, db):
        raise HTTPException(403, "My Students access not enabled for you.")
    match = _teacher_directory_matcher(tp, db)
    counts, classes = {}, {"10": 0, "12": 0}
    if match.owned:
        for sp in _directory_students(db).yield_per(1000):
            cls, subjects = match(sp)
            if not subjects:
                continue
            classes[cls] += 1
            for s in subjects:
                card = counts.setdefault((cls, s["code"]), {
                    "subject": s["name"], "class": cls, "code": s["code"], "count": 0})
                card["count"] += 1
    out = sorted(counts.values(), key=lambda x: (-x["count"], x["subject"], x["class"], x["code"]))
    return {"total": sum(classes.values()), "subjects": out, "classes": classes}



# ===== TEACHER: VIEW SUBMISSIONS + GIVE MARKS =====
@router.get("/dpp-results")
def teacher_dpp_results(db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    """Every DPP the teacher uploaded, with submission counts (submitted /
    checked / pending) so the DPP Result page can show progress at a glance."""
    from models import Material, MaterialView, StudentProfile
    tp = get_teacher_profile(current_user, db)
    subs = tp.subjects or []
    dpps = db.query(Material).options(defer(Material.content_b64)).filter(
        Material.material_type == "dpp",
        Material.subject.in_(subs)).order_by(Material.created_at.desc()).all() if subs else []
    ids = [m.id for m in dpps]
    answers = db.query(Material).options(defer(Material.content_b64)).filter(
        Material.material_type == "answer",
        Material.parent_id.in_(ids)).all() if ids else []
    # how many students should be doing each DPP (same subject)
    roster = {}
    for sp in db.query(StudentProfile).options(defer(StudentProfile.photo_b64)).all():
        for s in (sp.subjects or []):
            roster[s] = roster.get(s, 0) + 1
    views, downloads = {}, {}
    if ids:
        for v in db.query(MaterialView).filter(MaterialView.material_id.in_(ids)).all():
            (downloads if v.action == "download" else views).setdefault(v.material_id, set()).add(v.student_id)
    out = []
    for m in dpps:
        mine = [a for a in answers if a.parent_id == m.id]
        checked = sum(1 for a in mine if (a.marks or "").strip())
        total_students = roster.get(m.subject, 0)
        out.append({
            "id": m.id, "subject": m.subject, "chapter": m.chapter, "part": m.part,
            "title": m.title, "filename": m.filename,
            "date": str(m.created_at)[:10] if m.created_at else "",
            "views": len(views.get(m.id, ())), "downloads": len(downloads.get(m.id, ())),
            "submitted": len(mine), "checked": checked, "pending": len(mine) - checked,
            "total_students": total_students,
        })
    totals = {
        "dpps": len(out),
        "submitted": sum(o["submitted"] for o in out),
        "checked": sum(o["checked"] for o in out),
        "pending": sum(o["pending"] for o in out),
    }
    return {"totals": totals, "rows": out}


@router.get("/submissions")
def teacher_submissions(parent_id: int, db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    from models import Material
    subs = db.query(Material).options(defer(Material.content_b64)).filter(Material.material_type == "answer",
                                     Material.parent_id == parent_id).order_by(Material.created_at.desc()).all()
    return [{"id": m.id, "student_name": m.student_name, "marks": m.marks,
             "date": str(m.created_at)[:16]} for m in subs]

@router.post("/submission/{sid}/marks")
def set_marks(sid: int, payload: dict, db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    from models import Material, StudentProfile, Notification
    m = db.query(Material).options(defer(Material.content_b64)).filter(Material.id == sid, Material.material_type == "answer").first()
    if not m:
        raise HTTPException(status_code=404, detail="Submission not found")
    m.marks = str(payload.get("marks", "")).strip()
    # notify student
    if m.student_id:
        sp = db.query(StudentProfile).filter(StudentProfile.id == m.student_id).first()
        if sp and sp.user:
            db.add(Notification(user_id=sp.user_id, title="DPP Checked!",
                                message=f"{current_user.name} checked your {m.subject} DPP. Marks: {m.marks}",
                                notif_type="marks"))
    db.commit()
    return {"message": "Marks save ho gaye!"}

# ===== TEACHER: OWN PHOTO + MY STUDENTS LIST =====
@router.get("/my-photo")
def teacher_my_photo(db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    import base64
    from fastapi import Response
    tp = get_teacher_profile(current_user, db, with_photo=True)
    if not tp.photo_b64:
        raise HTTPException(status_code=404, detail="No photo")
    resp = __import__("r2_storage").photo_response(tp.photo_b64)
    # v165: this URL is identical for every teacher (the user is resolved from the
    # token), so the browser must never cache the response/redirect - otherwise the
    # next user who logs in on the same browser gets served the previous user's photo.
    try:
        resp.headers["Cache-Control"] = "no-store, private, max-age=0"
        resp.headers["Vary"] = "Authorization"
    except Exception:
        pass
    return resp

@router.get("/teacher/{tid}/photo")
def teacher_peer_photo(tid: int, db: Session = Depends(get_db), current_user=Depends(get_current_user)):
    """v112: doubt thread avatar — kisi bhi teacher ki photo (fallback initials).
    Any signed-in user (teacher/admin) — admin needs it for the DPP PDF header."""
    import base64
    from fastapi import Response
    tp = db.query(TeacherProfile.photo_b64).filter(TeacherProfile.id == tid).first()
    if not tp or not tp.photo_b64:
        raise HTTPException(status_code=404, detail="No photo")
    return __import__("r2_storage").photo_response(tp.photo_b64)

@router.get("/student/{sid}/photo")
def teacher_student_photo(sid: int, db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    """Directory avatars follow the same access toggle and scope as profile details."""
    from models import StudentProfile as S
    tp = _teacher_directory_scope(current_user, db)
    if not _teacher_sees_students(tp, db):
        raise HTTPException(403, "My Students access not enabled for you.")
    sp = _directory_students(db).filter(S.id == sid).first()
    if not sp or not _teacher_directory_matcher(tp, db)(sp)[1]:
        raise HTTPException(403, "This student is not in your subjects.")
    photo = db.query(S.photo_b64).filter(S.id == sid).scalar()
    if not photo:
        raise HTTPException(status_code=404, detail="No photo")
    response = __import__("r2_storage").photo_response(photo)
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Vary"] = "Authorization"
    return response

def _subj_key(name):
    """Subject naam ko compare karne layak banata hai: extra space, case aur
    "(Class 12)" jaisa suffix hata deta hai. Excel upload se aksar "Physics "
    jaise trailing space aa jaate the aur student teacher ki list me hi
    nahi dikhta tha."""
    t = str(name or "")
    t = re.sub(r"\((?:class\s*)?\d+(?:th)?\)", " ", t, flags=re.I)
    t = re.sub(r"[^a-z0-9]+", " ", t.lower())
    return " ".join(t.split()).strip()


def _teacher_roster_rows(db, tp, ids):
    """One bounded page, with batch names joined once. Never select photo bytes."""
    from models import StudentProfile as S, Batch
    from admin_routes import _session_friendly, _session_id_to_batch_label
    match = _teacher_directory_matcher(tp, db)
    by_id = {}
    for start in range(0, len(ids), 800):
        rows = (_directory_students(
            db, S.batch_name, S.exam_session, S.phone, S.email, S.medium, S.nios_ref,
            S.exam_stream, S.goal, S.goal_custom, S.last_seen, S.is_verified,
            func.length(S.photo_b64).label("photo_present"), User.name,
            User.user_id.label("login"), Batch.name.label("batch_display"),
            Batch.session.label("batch_session"))
            .outerjoin(Batch, Batch.id == S.batch_id)
            .filter(S.id.in_(ids[start:start+800])))
        for sp in rows:
            cls, matched = match(sp)
            if not matched:
                continue
            all_courses, _ = match.catalog.resolve_many(sp.subjects, cls)
            batch = (sp.batch_display or "").strip() or (sp.batch_name or "").strip()
            ses = (sp.batch_session or "").strip() or _session_id_to_batch_label(db, sp.exam_session or "")
            by_id[sp.id] = {
                "id": sp.id, "name": sp.name or "", "phone": sp.phone, "class": cls,
                "user_id": sp.login, "batch": batch, "batch_session": ses,
                "batch_label": " — ".join(s for s in (batch, ses) if s),
                "medium": sp.medium, "email": sp.email, "class_name": sp.class_name,
                "nios_ref": sp.nios_ref, "exam_session": sp.exam_session,
                "exam_session_label": _session_friendly(sp.exam_session or ""),
                "exam_stream": sp.exam_stream, "goal": sp.goal_custom if sp.goal == "other" else sp.goal,
                "last_seen": sp.last_seen.strftime("%d %b %Y, %I:%M %p") if sp.last_seen else None,
                "is_verified": bool(sp.is_verified), "has_photo": bool(sp.photo_present),
                "all_subjects": [match.catalog.display(s) for s in all_courses],
                "subjects": [match.catalog.display(s) for s in matched],
                "subject_codes": [s["code"] for s in matched]}
    return [by_id[k] for k in ids if k in by_id]


def _directory_level(value):
    from subject_identity import normalize_class
    cls = normalize_class(value)
    if str(value or "").strip() and not cls:
        raise HTTPException(422, "Select Class 10 or Class 12.")
    return cls


@router.get("/my-students-list")
def teacher_my_students_list(q: str = "", subject: str = "", cls: str = "", db: Session = Depends(get_db),
                             current_user=Depends(get_teacher), page: int = 0, size: int = 30,
                             session: str = "", medium: str = "", code: str = ""):
    from models import StudentProfile as S, Batch
    tp = _teacher_directory_scope(current_user, db)
    if not _teacher_sees_students(tp, db):
        raise HTTPException(403, "My Students access not enabled for you.")
    match = _teacher_directory_matcher(tp, db)
    want_cls = _directory_level(cls)
    allowed = {pair for pair in match.owned if not want_cls or pair[0] == want_cls}
    if subject or code:
        allowed = {pair for pair in allowed
                   if (course := _assignment_subject(match.catalog, {
                       "class": pair[0], "subject": subject, "code": code}))
                   and course["code"] == pair[1]}
    from sqlalchemy import or_
    tokens = q.strip().split()[:10]
    items, sessions, no_session = [], set(), 0
    if allowed:
        candidates = _directory_students(db, S.exam_session, S.medium, User.name)
        if tokens:
            candidates = candidates.outerjoin(Batch, Batch.id == S.batch_id)
            for token in tokens:
                pattern = "%" + token.replace("!", "!!").replace("%", "!%").replace("_", "!_") + "%"
                candidates = candidates.filter(or_(*(field.ilike(pattern, escape="!") for field in
                    (User.name, User.user_id, S.phone, S.batch_name, Batch.name))))
        for sp in candidates.yield_per(1000):
            level, matched = match(sp)
            if not any((level, s["code"]) in allowed for s in matched):
                continue
            exam_session = (sp.exam_session or "").strip()
            if exam_session:
                sessions.add(exam_session)
            else:
                no_session += 1
            if session and (exam_session or "__none__") != session:
                continue
            if medium and (sp.medium or "").strip().casefold() != medium.strip().casefold():
                continue
            nm = (sp.name or "").casefold()
            items.append((nm, sp.id))
    items.sort()
    total = len(items)
    if page > 0:
        size = max(1, min(size, 100))
        page = min(page, max(1, (total + size - 1)//size))
        items = items[(page-1)*size:page*size]
    result = {"total": total, "students": _teacher_roster_rows(db, tp, [sid for _, sid in items])}
    if page > 0:
        result.update(page=page, size=size, sessions=sorted(sessions), no_session=no_session)
    return result


@router.get("/student/{sid}/profile")
def teacher_student_profile(sid: int, db: Session = Depends(get_db),
                            current_user=Depends(get_teacher)):
    tp = _teacher_directory_scope(current_user, db)
    if not _teacher_sees_students(tp, db):
        raise HTTPException(403, "My Students access not enabled for you.")
    records = _teacher_roster_rows(db, tp, [sid])
    if not records:
        raise HTTPException(403, "This student is not in your subjects.")
    return records[0]



# ===== TEACHER -> ADMIN MESSAGE =====
@router.post("/message-admin")
def teacher_message_admin(payload: dict, db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    title = (payload.get("title") or "").strip()
    message = (payload.get("message") or "").strip()
    if not title or not message:
        raise HTTPException(status_code=400, detail="Title and message are required")
    admins = db.query(User).filter(User.role == "admin").all()
    sender = current_user.name
    for a in admins:
        notify(db, a.id, f"\u2709\ufe0f {sender}: {title}", message, "teacher_to_admin")
    db.commit()
    return {"message": "Message sent to the admin"}

# ===== MISSED-CLASS self-heal: same physical class mirror + batch-start cutoff =====
def _batch_start_map(db):
    """{batch_id: start_date} un batches ke liye jinki start_date set hai. Batch-scoped class jo
    apne batch ke start_date se PEHLE ki hai = bogus (batch tab exist hi nahi karta tha) -> missed
    me kabhi nahi dikhni chahiye (e.g. naya batch 10 Nov se start hua -> usse pehle ki 'classes')."""
    try:
        from models import Batch
        out = {}
        for b in db.query(Batch.id, Batch.start_date).all():
            if b[1] is not None:
                out[b[0]] = b[1]
        return out
    except Exception:
        return {}


def _entry_before_batch_start(e, bmap):
    """True agar ye batch-scoped entry apne batch ke start_date se pehle ki hai."""
    try:
        bid = getattr(e, "batch_id", None)
        if not bid or e.entry_date is None:
            return False
        sd = bmap.get(bid)
        return bool(sd and e.entry_date < sd)
    except Exception:
        return False


def _class_status(e, today=None):
    """Upcoming | Live | Completed | Missed based on date/time + completed flag."""
    # Linked test slot = done (test timetable se connect ho gaya -> report dubara nahi maangni).
    # Mirror slot (same physical class kisi aur batch me already done) bhi completed hi hai.
    if getattr(e, "completed", False) or getattr(e, "linked_test_id", None) or getattr(e, "mirror_of_id", None):
        return "Completed"
    today = today or ist_today()
    if e.entry_date is None:
        return "Upcoming"
    if e.entry_date < today:
        return "Missed"
    if e.entry_date > today:
        return "Upcoming"
    return "Pending"  # today, not yet completed

@router.get("/my-classes")
def teacher_my_classes(scope: str = "all", db: Session = Depends(get_db), current_user=Depends(get_teacher), overview: bool = False, scheduled: bool = False):
    from models import TimetableEntry
    from sqlalchemy import or_
    tp = _schedule_profile(current_user, db)
    subs = tp.subjects or []
    if not subs and not scheduled:
        return {"today": [], "missed": 0, "completed": 0, "recent": []} if overview else []
    names = _subj_scope_for(db, TimetableEntry, subs)
    if names:
        _reconcile_test_tt(db, tp, list(names))
    today = ist_today()
    q = db.query(TimetableEntry).options(defer(TimetableEntry.shift_plan)).filter(
        _schedule_filter(tp, names))
    if scope == "today":
        q = q.filter(TimetableEntry.entry_date == today)
    if overview:
        # Future plans belong to Full Timetable. Retain any early completed reports.
        q = q.filter(or_(TimetableEntry.entry_date <= today, TimetableEntry.completed == True))
    q = q.order_by(TimetableEntry.entry_date, TimetableEntry.time_text, TimetableEntry.id)
    entries = _schedule_rows(db, tp, q.all(), history=True)
    entries.sort(key=lambda e: (str(e.entry_date or ""), clock_sort(e.time_text), e.id))

    today_entries = [e for e in entries if e.entry_date == today]
    states = _today_material_states(db, today_entries, subs)
    links = _tt_note_links(db, tp, today_entries)

    def row(e):
        d = (_tt_today_row(e, names.get(e.subject), today, states, links)
             if e.id in states else _serialize_tt(e, names.get(e.subject)))
        d["live_status"] = _class_status(e, today)
        if d["live_status"] == "Completed":
            d["completed"] = True
        return d

    if not overview:
        return _tag_tt_batches(db, [row(e) for e in entries])
    done = [e for e in entries if _class_status(e, today) == "Completed"]
    missed = sum(_class_status(e, today) == "Missed" and not _tt_is_test_entry(e) for e in entries)
    daily = [row(e) for e in today_entries]
    recent = [row(e) for e in reversed(done[-24:])]
    _tag_tt_batches(db, daily + recent)
    return {"today": daily, "missed": missed, "completed": len(done), "recent": recent}


def _set_class_report_fields(e, payload):
    previous_chapter = None
    e.completed = True
    e.completed_at = datetime.now()
    e.topic_covered = (payload.get("topic_covered") or e.chapter or "").strip() or None
    # Crash course: is class me complete hue chapters (multi-select). Distinct progress isse banti hai.
    _cd = payload.get("chapters_done")
    if isinstance(_cd, list):
        _clean = []
        for x in _cd:
            x = str(x).strip()
            if x and x not in _clean:
                _clean.append(x)
        if _clean:
            if re.fullmatch(r"day\s*\d+", (e.part or "").strip(), re.I):
                previous_chapter = e.chapter or ""
            e.chapter = " | ".join(_clean)
            e.topic_covered = " | ".join(_clean)
    e.start_time = clock_input(payload.get("start_time"), True) or None
    e.end_time = clock_input(payload.get("end_time"), True) or None
    e.homework = (payload.get("homework") or "").strip() or None
    e.dpp_given = bool(payload.get("dpp_given"))
    e.remarks = (payload.get("remarks") or "").strip() or None
    return previous_chapter


def _tt_report_members(db, tp, entry):
    from models import TimetableEntry as T
    from sqlalchemy import or_
    root_id = entry.mirror_of_id or entry.id
    linked = (db.query(T).options(defer(T.shift_plan)).filter(
        or_(T.id == root_id, T.mirror_of_id == root_id), T.archive_gen_id.is_(None))
        .order_by(T.id).with_for_update().all())
    return _tt_note_links(db, tp, linked).get(entry.id, [entry])


def _tt_notes_notify(destinations, subject, title):
    from database import SessionLocal
    db = SessionLocal()
    try:
        recipients = set()
        for batch_id, grade in destinations:
            recipients.update(_tt_student_users(db, subject, batch_id, grade))
        for uid in recipients:
            notify(db, uid, "New class notes", (subject + " · " + title)[:220], "new_material")
        db.commit()
    except Exception:
        db.rollback()
    finally:
        db.close()


@router.post("/class/{entry_id}/notes")
def teacher_fill_notes(entry_id: int, payload: dict, background_tasks: BackgroundTasks = None,
                       db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    """One file, one transaction. Only fill missing copies on this specific report.
    Refresh on a stale destination list. Never infer a batch from a course name."""
    from models import TimetableEntry as T, Material
    tp = get_teacher_profile(current_user, db)
    try:
        pdf = payload.get("pdf_b64")
        if not isinstance(pdf, str) or len(pdf) > 28_000_000:
            raise ValueError
        raw = base64.b64decode(pdf.split(",", 1)[-1], validate=True)
        if len(raw) > 20 * 1024 * 1024 or b"%PDF-" not in raw[:1024]:
            raise ValueError
        del raw
    except (TypeError, ValueError):
        raise HTTPException(400, "Choose a valid PDF up to 20 MB.")
    try:
        chosen = (_et14_select(db, tp, entry_id, "notes", payload)
                  if "batch_selection" in payload else None)
        e = chosen[0] if chosen is not None else db.query(T).filter(T.id == entry_id).with_for_update().first()
        if (not _can_delete_schedule(tp, e) or not e.completed or not _tt_running(db, [e])
                or e.linked_test_id or e.entry_type == "event"):
            raise HTTPException(409, "This class is no longer available. Refresh your timetable.")
        entries = chosen if chosen is not None else _tt_report_members(db, tp, e)
        states = _today_material_states(db, entries, [e.subject])
        missing = [x for x in entries if "notes" not in states[x.id]]
        if chosen is not None and len(missing) != len(chosen):
            raise HTTPException(409, "Notes changed. Review the selected batches again.")
        if not missing:
            db.rollback()
            return {"uploaded": 0, "already_saved": True}
        if chosen is None and (payload.get("entries") != sorted([[x.id, x.batch_id] for x in missing])
                or payload.get("date") != str(e.entry_date) or payload.get("chapter") != (e.chapter or "")
                or payload.get("part") != (e.part or "")):
            raise HTTPException(409, "This lesson or its batches changed. Refresh before uploading.")
        title = (str(payload.get("title") or "").strip() or e.chapter or e.subject or "Class notes")[:190]
        filename = str(payload.get("pdf_filename") or "Notes.pdf")[:190]
        stored = __import__("r2_storage").normalize(pdf, "materials", "application/pdf")
        if not stored:
            raise HTTPException(503, "Notes could not be saved. Please retry.")
        for item in missing:
            db.add(Material(teacher_id=tp.id, teacher_name=current_user.name, subject=item.subject,
                class_name=item.class_name, chapter=item.chapter, part=item.part, batch_id=item.batch_id,
                material_type="notes", title=title, filename=filename, content_b64=stored))
        targets = [(x.batch_id, x.class_name) for x in missing]
        subject = e.subject
        db.commit()
    except Exception:
        db.rollback()
        raise
    if background_tasks is not None:
        background_tasks.add_task(_tt_notes_notify, targets, subject, title)
    return {"uploaded": len(targets)}



@router.post("/class/{entry_id}/report")
def teacher_publish_report(entry_id: int, payload: dict, background_tasks: BackgroundTasks = None,
                           db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    """One database commit for report, lecture, notes and batch mirrors.
    The timetable row is the serialization point for repeat clicks and lost responses.
    Existing /complete and /lecture remain available to older clients.
    """
    from models import TimetableEntry
    pdf = payload.get("pdf_b64")
    try:
        if not isinstance(pdf, str) or b"%PDF-" not in base64.b64decode(pdf.split(",", 1)[-1], validate=True)[:1024]:
            raise ValueError
    except (TypeError, ValueError):
        raise HTTPException(400, "Please select a valid notes PDF")
    if not str(payload.get("end_time") or "").strip():
        raise HTTPException(400, "End time is required")
    tp = get_teacher_profile(current_user, db)
    try:
        chosen = None
        if "batch_selection" in payload:
            # A network retry after commit sees a different selection snapshot.
            # Acknowledge the existing report without ever expanding its audience.
            prior = (db.query(Lecture.id).join(TimetableEntry, Lecture.timetable_entry_id == TimetableEntry.id)
                     .filter(TimetableEntry.id == entry_id, TimetableEntry.archive_gen_id.is_(None),
                             TimetableEntry.completed.is_(True), Lecture.teacher_id == tp.id,
                             Lecture.is_active.is_(True), func.length(Lecture.pdf_b64) > 0).first())
            if prior:
                original = db.query(TimetableEntry).filter(TimetableEntry.id == entry_id).first()
                if _can_delete_schedule(tp, original) and _tt_running(db, [original]):
                    db.rollback()
                    return {"id": prior.id, "already_saved": True, "also_marked_batches": 0}
            chosen = _et14_select(db, tp, entry_id, "report", payload)
        entry = chosen[0] if chosen is not None else (
            db.query(TimetableEntry).filter(TimetableEntry.id == entry_id,
                    TimetableEntry.archive_gen_id.is_(None)).with_for_update().first())
        if not _can_delete_schedule(tp, entry) or not _tt_running(db, [entry]):
            raise HTTPException(404, "Class not found in this batch session")
        if entry.mirror_of_id:
            raise HTTPException(409, "This class is already linked to another report. Refresh the timetable.")
        previous = (db.query(Lecture.id, Lecture.teacher_id).filter(
                    Lecture.timetable_entry_id == entry_id, Lecture.is_active.is_(True),
                    func.length(Lecture.pdf_b64) > 0).with_for_update().first())
        if previous and entry.completed and previous.teacher_id == tp.id:
            db.rollback()
            return {"id": previous.id, "already_saved": True, "also_marked_batches": 0}
        if previous:
            raise HTTPException(409, "Existing lecture found. Check the class before submitting another report.")
        # Support interrupted legacy submissions without changing the original completion.
        recovering = bool(entry.completed)
        mirrors = []
        if not recovering:
            before = _set_class_report_fields(entry, payload)
            mirrors = _group_propagate_completion(db, entry, payload, staged=True, profile=tp,
                                                  previous_chapter=before, selected=chosen)
            db.flush()  # material fan-out reads mirror_of_id, with autoflush disabled
        subject = entry.subject or ""
        chapter, part = entry.chapter or "", entry.part or ""
        # Keep complete text on the timetable and material. Lecture cards have
        # shorter VARCHAR display fields, especially for multi-chapter crash classes.
        title = (chapter or "Lecture") + (" – " + part if part else "")
        if len(title) > 200:
            title = title[:199] + "…"
        lecture = _save_lecture({
            "subject": subject, "chapter": chapter or None, "part": part or None,
            "title": title, "lecture_date": str(entry.entry_date) if entry.entry_date else None,
            "timetable_entry_id": entry.id, "homework": entry.homework, "pdf_b64": pdf,
            "pdf_filename": str(payload.get("pdf_filename") or "notes.pdf")[:200]
        }, None, db, current_user, staged=True, selected=chosen)
        name = current_user.name or "Your teacher"
        dpp_given = bool(entry.dpp_given)
        db.commit()
    except Exception:
        db.rollback()
        raise
    if not recovering:
        _maybe_warn_late(db, tp, entry)
    if background_tasks is not None:
        if not recovering:
            background_tasks.add_task(_notify_class_done, subject, chapter, part, name, dpp_given,
                                      lecture["destinations"])
        else:
            # A normal completion already sends notes, DPP and verification
            # instructions to the same recipients. Recovery only posts notes.
            background_tasks.add_task(_notify_lecture_students, subject, title, name, lecture["destinations"])
    return {"id": lecture["id"], "also_marked_batches": len(mirrors), "recovered": recovering,
            "updated": len(chosen) if chosen is not None else len(mirrors) + 1}


@router.post("/class/{entry_id}/complete")
def teacher_complete_class(entry_id: int, payload: dict, background_tasks: BackgroundTasks = None,
                           db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    from models import TimetableEntry
    tp = get_teacher_profile(current_user, db)
    chosen = (_et14_select(db, tp, entry_id, "report", payload)
              if "batch_selection" in payload else None)
    e = chosen[0] if chosen is not None else db.query(TimetableEntry).filter(TimetableEntry.id == entry_id).first()
    if not _can_delete_schedule(tp, e) or not _tt_running(db, [e]):
        raise HTTPException(404, "Class not found in this batch session")
    if e.mirror_of_id or (chosen is not None and e.completed):
        raise HTTPException(409, "Already reported. Refresh the timetable.")
    before = _set_class_report_fields(e, payload)
    _mir = _group_propagate_completion(db, e, payload, staged=True, profile=tp,
                                       previous_chapter=before, selected=chosen)
    destinations = None
    if background_tasks is not None and e.batch_id is not None:
        destinations = [(bid, cls) for bid, cls in db.query(
            TimetableEntry.batch_id, TimetableEntry.class_name).filter(
            TimetableEntry.id.in_([e.id] + _mir))]
    db.commit()
    _maybe_warn_late(db, tp, e)
    if background_tasks is not None:
        background_tasks.add_task(_notify_class_done, e.subject, e.chapter or "",
                                  e.part or "", current_user.name or "Your teacher",
                                  bool(e.dpp_given), destinations)
    return {"message": "Class marked as completed.", "also_marked_batches": len(_mir or [])}


@router.get("/crash-progress")
def teacher_crash_progress(batch: int = 0, subject: str = "", class_level: str = "",
                           db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    """Crash course progress for a subject in a batch = DISTINCT completed chapters / syllabus total.
    No double-count (union of distinct chapter names), capped at the subject's total chapters."""
    from models import TimetableEntry
    total_titles = []
    try:
        from video_tasks import _chapters_for, crash_clean_chapters
        titles, _src = _chapters_for(db, 0, subject, class_level or "", "pe", "")
        raw = []
        for t in (titles or []):
            nm = t if isinstance(t, str) else (t.get("title") if isinstance(t, dict) else str(t))
            nm = (nm or "").strip()
            if nm:
                raw.append(nm)
        total_titles = crash_clean_chapters(raw)   # tests hatao + duplicate merge
    except Exception:
        total_titles = []
    try:
        from video_tasks import crash_norm_key
    except Exception:
        def crash_norm_key(x):
            return (x or "").strip().lower()
    total_keys = {}
    for t in total_titles:
        k = crash_norm_key(t)
        if k and k not in total_keys:
            total_keys[k] = t
    total = len(total_keys)
    q = db.query(TimetableEntry).filter(TimetableEntry.subject == subject,
                                        TimetableEntry.part.like("Day %"),
                                        TimetableEntry.archive_gen_id.is_(None),
                                        TimetableEntry.completed == True)
    if batch:
        q = q.filter(TimetableEntry.batch_id == batch)
    done_keys = set()
    for e in q.all():
        for ch in (e.chapter or "").split("|"):
            ch = ch.strip()
            if ch:
                k = crash_norm_key(ch)
                if k:
                    done_keys.add(k)
    if total_keys:
        matched = done_keys & set(total_keys.keys())
        done_list = sorted(total_keys[k] for k in matched)
        done = len(matched)
    else:
        done_list = []
        done = len(done_keys)
    if total:
        done = min(done, total)
    return {"done": done, "total": total, "done_chapters": done_list, "total_chapters": total_titles}


@router.post("/crash-add-day")
def teacher_crash_add_day(payload: dict = Body(...), db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    """Teacher apne crash-course subject me ek naya Day add kare (agar PDF se parse na hui ho).
    Sirf apne subject me, chune batch me. chapter khaali (baad me bhare), status approved."""
    from models import TimetableEntry
    tp = get_teacher_profile(current_user, db)
    try:
        batch_id = int(payload.get("batch_id") or 0)
    except Exception:
        batch_id = 0
    subject = (payload.get("subject") or "").strip()
    class_name = (payload.get("class_name") or "").strip()
    try:
        day = int(payload.get("day") or 0)
    except Exception:
        day = 0
    date = (payload.get("date") or "").strip()
    time = clock_input(payload.get("time"), True, True)
    if not (batch_id and subject and day):
        raise HTTPException(status_code=400, detail="Batch, subject aur Day number zaroori hai.")
    if subject not in (tp.subjects or []):
        raise HTTPException(status_code=403, detail="Ye aapka subject nahi hai.")
    edate = None
    try:
        edate = datetime.strptime(date, "%Y-%m-%d").date()
    except Exception:
        edate = None
    bids = [batch_id]
    if "batch_selection" in payload:
        groups = _et14_series_selected(db, tp, "crash", payload)
        bids = [group[0].batch_id for group in groups]
        _et14_date_guard(db, bids, [edate])
        duplicate = db.query(TimetableEntry.batch_id).filter(
            TimetableEntry.batch_id.in_(bids), TimetableEntry.subject == subject,
            TimetableEntry.class_name == class_name, TimetableEntry.archive_gen_id.is_(None),
            func.lower(TimetableEntry.part) == ("day %s" % day)).with_for_update().first()
        if duplicate:
            raise HTTPException(409, f"Day {day} already exists in batch #{duplicate[0]}. Review the batches.")
    entries = [TimetableEntry(teacher_id=tp.id, subject=subject, class_name=class_name, batch_id=bid,
                       chapter="", part=("Day %s" % day), entry_date=edate,
                       day=(edate.strftime("%A") if edate else None),
                       time_text=(time or None), entry_type="lecture", status="approved") for bid in bids]
    db.add_all(entries)
    db.commit()
    return {"ok": True, "id": entries[0].id, "added": len(entries)}


def _maybe_warn_late(db, tp, entry):
    """If this teacher has now started more than _LATE_WARN_THRESHOLD classes late
    this month, remind them once. Repeat delays hurt the institute's reputation and
    unsettle students, so the reminder is sent automatically."""
    try:
        from models import TimetableEntry
        d = _delay_of(entry)
        if _delay_band(d) not in ("minor", "late"):
            return
        today = ist_today()
        month_start = date(today.year, today.month, 1)
        rows = db.query(TimetableEntry).filter(
            TimetableEntry.teacher_id == tp.id,
            TimetableEntry.completed == True,
            TimetableEntry.entry_date >= month_start).all()
        late = sum(1 for r in rows if _delay_band(_delay_of(r)) in ("minor", "late"))
        if late <= _LATE_WARN_THRESHOLD or not tp.user:
            return
        title = "\u26a0\ufe0f Class Punctuality Reminder"
        # only remind once a month
        seen = db.query(Notification).filter(
            Notification.user_id == tp.user_id, Notification.title == title,
            Notification.created_at >= datetime(today.year, today.month, 1)).first()
        if seen:
            return
        msg = ("Your classes started late %d times this month.\n\n"
               "This affects MVS Foundation's reputation and makes the children anxious. "
               "It will also reflect in your monthly report.\n\n"
               "Please start your classes on time." % late)
        notify(db, tp.user_id, title, msg, "warning")
        db.commit()
    except Exception:
        db.rollback()


def _tt_alert_user_ids(db, subject, destinations):
    """None means legacy global content. Scoped reports never fall back to all students."""
    if destinations is None:
        from models import StudentProfile as sp
        rows = db.query(sp.user_id, sp.subjects).join(User, sp.user_id == User.id)
        return {uid for uid, subjects in rows if subject in (subjects or [])}
    return {uid for batch, grade in destinations if batch is not None
            for uid in _tt_student_users(db, subject, batch, grade)}


def _notify_class_done(subject, chapter, part, teacher_name, dpp_given, destinations=None):
    """Tell the subject's students the class report is up, and guide them to the
    class notes / DPP / verification so they know exactly what to do next."""
    from database import SessionLocal
    db = SessionLocal()
    try:
        topic = " \u00b7 ".join([x for x in (chapter, part) if x])
        msg = ("%s completed the %s class%s.\n"
               "\u2022 Class notes: Materials \u2192 %s\n"
               "%s"
               "\u2022 Open the Time Table and tap 'Mark Done' to verify the lecture (earn XP)."
               % (teacher_name, subject, (" (" + topic + ")") if topic else "", subject,
                  ("\u2022 DPP: download it from the DPP Submit page, solve it and upload it back\n"
                   if dpp_given else "")))
        for uid in _tt_alert_user_ids(db, subject, destinations):
            notify(db, uid, "\U0001F4DA %s class complete" % subject, msg, "class")
        db.commit()
    except Exception:
        db.rollback()
    finally:
        db.close()

def _teacher_report_profile(db, current_user):
    profile = db.query(TeacherProfile.id, TeacherProfile.subjects, TeacherProfile.subject_classes).filter(
        TeacherProfile.user_id == current_user.id).first()
    if not profile:
        raise HTTPException(404, "Teacher profile not found")
    return profile


def _teacher_material_counts(db, subjects):
    from models import Material
    if not subjects:
        return {}
    return dict(db.query(Material.material_type, func.count(Material.id))
                .filter(Material.subject.in_(subjects)).group_by(Material.material_type).all())


@router.get("/compliance")
def teacher_compliance(db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    from models import TimetableEntry, Material
    from sqlalchemy import or_
    tp = get_teacher_profile(current_user, db)
    subs = tp.subjects or []
    subj_count = max(1, len(subs))
    today = ist_today()
    month_start = date(today.year, today.month, 1)
    if subs:
        _reconcile_test_tt(db, tp)
    tt = TimetableEntry
    classes = db.query(tt.teacher_id, tt.part, tt.class_name, tt.subject, tt.entry_date, tt.batch_id,
                       tt.completed, tt.linked_test_id, tt.mirror_of_id).filter(TimetableEntry.subject.in_(subs),
        or_(TimetableEntry.status == None, TimetableEntry.status != "pending"),
        TimetableEntry.entry_type == "chapter").all() if subs else []
    classes = _class_filter(tp, classes)   # teacher ki class hi (dual-class merge na ho)
    _bmap = _batch_start_map(db)
    # batch start se pehle ki bogus classes due me nahi; mirror/linked-test = completed hi hain
    due = [c for c in classes if c.entry_date and c.entry_date <= today
           and not _entry_before_batch_start(c, _bmap)]
    completed = [c for c in due if (getattr(c, "completed", False)
                 or getattr(c, "linked_test_id", None) or getattr(c, "mirror_of_id", None))]
    counts = _teacher_material_counts(db, subs)
    dpp_count = counts.get("dpp", 0)
    notes_count = counts.get("notes", 0)
    test_count = counts.get("test", 0)
    # component scores (0..1)
    cc = (len(completed) / len(due)) if due else 1.0
    dpp_s = min(1.0, dpp_count / subj_count)
    mat_s = min(1.0, notes_count / subj_count)
    test_s = min(1.0, test_count / subj_count)
    score = round(cc * 40 + dpp_s * 25 + mat_s * 20 + test_s * 15)
    band = "green" if score >= 81 else ("yellow" if score >= 61 else "red")
    return {
        "score": score, "band": band,
        "breakdown": {
            "class_completion": {"weight": 40, "pct": round(cc * 100), "got": round(cc * 40)},
            "dpp_upload": {"weight": 25, "pct": round(dpp_s * 100), "got": round(dpp_s * 25)},
            "study_material": {"weight": 20, "pct": round(mat_s * 100), "got": round(mat_s * 20)},
            "test_creation": {"weight": 15, "pct": round(test_s * 100), "got": round(test_s * 15)},
        },
        "stats": {
            "classes_due": len(due), "classes_completed": len(completed),
            "dpp_count": dpp_count, "notes_count": notes_count, "test_count": test_count,
            "classes_today": sum(1 for c in classes if c.entry_date == today),
            "completed_today": sum(1 for c in completed if c.entry_date == today),
            "pending_today": sum(1 for c in classes if c.entry_date == today and not getattr(c, "completed", False)),
            "missed": sum(1 for c in due if not getattr(c, "completed", False)),
            "subject_count": len(subs),
        }
    }

# ===== TEACHER: DOUBT STATS (pending, resolved, avg response time) =====
@router.get("/doubt-stats")
def teacher_doubt_stats(db: Session = Depends(get_db), current_user=Depends(get_teacher), badge: bool = False, activity: bool = False):
    from models import Doubt
    import doubt_metrics as _dm
    tp = _teacher_directory_scope(current_user, db)
    if badge:
        from sqlalchemy import or_
        # A single scoped aggregate keeps the badge light, including on teachers
        # whose new and resolved doubts offset each other between two checks.
        columns = [func.count(Doubt.id)]
        if activity:
            columns.append(func.max(Doubt.id))
        row = db.query(*columns).filter(
            Doubt.teacher_id == tp.id, Doubt.status == "pending",
            or_(Doubt.assigned_to_admin == False, Doubt.assigned_to_admin.is_(None))).one()
        result = {"pending": row[0]}
        if activity:
            result["latest_pending_id"] = row[1] or 0
        return result
    # sirf zaroori columns — blob (image/audio base64) load NAHI karte -> tez + kam RAM.
    rows = (db.query(Doubt.status, Doubt.resolved_at, Doubt.created_at, Doubt.assigned_to_admin,
                     Doubt.sla_snapshot)
            .filter(Doubt.teacher_id == tp.id).all())
    rows = [r for r in rows if not r[3]]   # admin ko assigned doubts meri responsibility se bahar

    def _st(v):
        return v.value if hasattr(v, "value") else v
    pending = sum(1 for r in rows if _st(r[0]) == "pending")
    resolved = sum(1 for r in rows if _st(r[0]) == "resolved")
    resolved_list = [r for r in rows if _st(r[0]) == "resolved" and r[1] and r[2]]
    sla_now = _dm.sla_hours(db)
    oh = _dm.office_cfg(db)
    on_time = late = 0
    office_total = 0
    for r in resolved_list:
        m = _dm.metrics_for(r[2], r[1], r[4], sla_now, oh)
        if not m:
            continue
        if m["late"]:
            late += 1
        else:
            on_time += 1
        office_total += m["office_minutes"]
    # average = office-hours-adjusted (raat ka waqt count nahi hota)
    avg_min = round(office_total / len(resolved_list)) if resolved_list else None
    return {"pending": pending, "resolved": resolved, "total": len(rows),
            "avg_response_minutes": avg_min, "on_time": on_time, "late": late,
            "office_hours": {"enabled": oh["enabled"], "start": oh["start"], "end": oh["end"]},
            "sla_hours": sla_now}

# ===== TEACHER: PERFORMANCE (aggregates + recent activity + monthly) =====
@router.get("/video-contribution")
def teacher_video_contribution(db: Session = Depends(get_db), current_user=Depends(get_teacher), summary: bool = False):
    """Phase 4: teacher ki video-initiative dashboard — proposal counts, approval/publication
    rates, reward points, top idea, full reward history + proposal lifecycle + duplicate flags."""
    import perf_engine as _pe
    tp = _teacher_report_profile(db, current_user)
    return _pe.video_contribution(db, tp, summary=summary)


# ===== TEACHER: VIDEO REVIEW (check the EDITED video before PM approves) =====
def _teacher_review_task(db, tp, tid):
    """Fetch a video task the teacher may review — must be creator OR a collab teacher."""
    from models import VideoTask as _VT
    from sqlalchemy import or_ as _or
    t = db.query(_VT).filter(_VT.id == int(tid)).first()
    if not t:
        raise HTTPException(404, "Task not found")
    try:
        from video_tasks import _collab_all_ids as _cai
        ids = _cai(t)
    except Exception:
        ids = [t.teacher_id]
    if tp.id not in ids:
        raise HTTPException(403, "This video is not assigned to you")
    return t


def _teacher_review_cards(db, uid, banner):
    """Only data displayed by the teacher cards and review dialog. No thumbnails or event timelines."""
    from models import (VideoTask as V, VideoTaskChapter as C, ProductionStaffProfile as Staff,
                        CreativeEditingBrief as Brief, TeacherRecordingFeedback as Feedback, User)
    from video_tasks import _collab_all_ids
    import production_core as pc
    from sqlalchemy import or_
    tid = db.query(TeacherProfile.id).filter(TeacherProfile.user_id == uid).scalar()
    if not tid:
        raise HTTPException(404, "Teacher profile not found")
    scope = (V.cancelled == False, or_(V.teacher_id == tid,V.collab_teacher_ids.like("%"+str(tid)+"%")))
    cols = [V.id,V.title,V.editor_id,V.teacher_id,V.collab_teacher_ids,V.teacher_review_status]
    if not banner:
        cols.extend([V.revision_count,V.edited_link,V.teacher_review_note,V.teacher_review_rating,
                     V.teacher_reviewer_name,V.teacher_reviewed_at,V.editor_instructions,V.creator_type])
    videos = [t for t in db.query(*cols).filter(*scope,V.lifecycle=="qc_pending",V.edited_link!="")
              if tid in _collab_all_ids(t)]
    projects = {t.id:t.title or t.subject or "Project" for t in
                db.query(V.id,V.title,V.subject,V.teacher_id,V.collab_teacher_ids).filter(
                    *scope,V.kind.in_(["project","one_shot","rapid_revision"])) if tid in _collab_all_ids(t)}
    chapters = []
    if projects:
        chapters = db.query(C.id,C.task_id,C.title,C.editor_id,C.edited_link,C.edit_review_status).filter(
            C.task_id.in_(projects), C.edit_state=="edited",C.edited_link!="",
            or_(C.edit_review_status == None,C.edit_review_status.in_(["","pending"]))).order_by(C.id).all()
    editors = {x.editor_id for group in (videos,chapters) for x in group if x.editor_id}
    feedback,briefs = {},{}
    if videos and not banner:
        ids = [t.id for t in videos]
        for model,mapping in ((Feedback,feedback),(Brief,briefs)):
            for item in db.query(model).filter(model.is_active==True,model.video_task_id.in_(ids),
                                                model.chapter_id==None).order_by(model.id.desc()):
                mapping.setdefault(item.video_task_id,item)
        editors.update(x.editor_id for x in feedback.values() if x.editor_id)
    names = {pid:n or "" for pid,n in db.query(Staff.id,User.name).join(User,User.id==Staff.user_id)
             .filter(Staff.id.in_(editors))} if editors else {}
    from video_tasks import _vtc_unread_bulk
    unread = _vtc_unread_bulk(db, uid, [t.id for t in videos])
    result = []
    for t in videos:
        row = dict(id=t.id,title=t.title,editor_name=names.get(t.editor_id,""),
                   teacher_review_status=t.teacher_review_status or "")
        if not banner:
            row.update(revision_count=t.revision_count or 0,edited_link=t.edited_link,
                       teacher_review_note=t.teacher_review_note or "",teacher_review_rating=t.teacher_review_rating,
                       teacher_reviewer_name=t.teacher_reviewer_name or "",teacher_reviewed_at=pc._dt(t.teacher_reviewed_at),
                       editor_instructions=t.editor_instructions or "",recording_feedback_applicable=pc.rec_fb_applicable(t))
            fb,br = feedback.get(t.id),briefs.get(t.id)
            try:
                row.update(recording_feedback=pc.recording_feedback_out(db,fb,staff_names=names),
                           recording_feedback_summary=pc.recording_feedback_summary(db,fb))
            except (ValueError,TypeError):
                row.update(recording_feedback=None,recording_feedback_summary=None)
            try:
                row.update(creative_brief=pc.creative_brief_out(db,br),creative_brief_summary=pc.creative_brief_summary(db,br))
            except (ValueError,TypeError):
                row.update(creative_brief=None,creative_brief_summary=None)
        row["review_unread"] = unread.get(t.id, {}).get("review", 0)
        result.append(row)
    for c in chapters:
        row = dict(is_chapter=True,id=c.task_id,task_id=c.task_id,chapter_id=c.id,title=c.title or "Chapter",
                   project_title=projects[c.task_id],editor_name=names.get(c.editor_id,""),
                   teacher_review_status=c.edit_review_status or "")
        if not banner:
            row["edited_link"] = c.edited_link
        result.append(row)
    result.sort(key=lambda d: (d["teacher_review_status"]=="approved",-d["id"]))
    return {"videos":result}


@router.get("/review-videos")
def teacher_review_videos(db: Session = Depends(get_db), current_user=Depends(get_teacher),
                          compact: bool = False, banner: bool = False):
    """Edited videos waiting for THIS teacher (creator/collab) to check before PM approval.
    Shows tasks in QC with an edited link, so the teacher can watch + approve or ask changes."""
    if compact or banner:
        return _teacher_review_cards(db,current_user.id,banner)
    from models import VideoTask as _VT
    from sqlalchemy import or_ as _or
    import production_core as _pc
    tp = get_teacher_profile(current_user, db)
    try:
        from video_tasks import _collab_all_ids as _cai
    except Exception:
        _cai = None
    cand = db.query(_VT).filter(
        _or(_VT.teacher_id == tp.id,
            _VT.collab_teacher_ids.like("%" + str(tp.id) + "%")),
        _VT.lifecycle == "qc_pending",
        _VT.cancelled == False).all()
    out = []
    for t in cand:
        try:
            if _cai and tp.id not in _cai(t):
                continue
        except Exception:
            if t.teacher_id != tp.id:
                continue
        if not (getattr(t, "edited_link", "") or ""):
            continue
        # timeline=True so the teacher's review card also carries the editor's recording feedback
        # and the creative brief (both are otherwise only attached in the detailed serializer).
        d = _pc.task_out(db, t, timeline=True)
        out.append(d)
    from video_tasks import _vtc_unread_bulk
    unread = _vtc_unread_bulk(db, current_user.id, [item["id"] for item in out])
    for item in out:
        item["review_unread"] = unread.get(item["id"], {}).get("review", 0)
    # ---- PROJECT / One-Shot / Rapid CHAPTERS whose EDITED video is awaiting THIS teacher's
    # review — surfaced on the SAME dashboard banner as normal tasks, so the teacher no longer
    # has to dig into the project section. Each click opens that exact chapter's review modal.
    try:
        from models import VideoTaskChapter as _VC
        _proj = db.query(_VT).filter(
            _or(_VT.teacher_id == tp.id,
                _VT.collab_teacher_ids.like("%" + str(tp.id) + "%")),
            _VT.kind.in_(["project", "one_shot", "rapid_revision"]),
            _VT.cancelled == False).all()
        _ptitle, _pids = {}, []
        for pt in _proj:
            try:
                if pt.teacher_id != tp.id and _cai and tp.id not in _cai(pt):
                    continue
            except Exception:
                if pt.teacher_id != tp.id:
                    continue
            _pids.append(pt.id)
            _ptitle[pt.id] = (getattr(pt, "title", "") or getattr(pt, "subject", "") or "Project")
        if _pids:
            _staff = {}
            try:
                from models import ProductionStaffProfile as _SP
                _chs = db.query(_VC).filter(_VC.task_id.in_(_pids)).all()
                _eids = [c.editor_id for c in _chs if getattr(c, "editor_id", None)]
                if _eids:
                    for s in db.query(_SP).filter(_SP.id.in_(list(set(_eids)))).all():
                        _staff[s.id] = (s.user.name if s.user else "") or ""
            except Exception:
                _chs = db.query(_VC).filter(_VC.task_id.in_(_pids)).all()
            for c in _chs:
                if (getattr(c, "edit_state", "") or "") != "edited":
                    continue
                if (getattr(c, "edit_review_status", "") or "") not in ("", "pending"):
                    continue
                if not (getattr(c, "edited_link", "") or ""):
                    continue
                out.append({
                    "is_chapter": True,
                    "id": c.task_id,
                    "chapter_id": c.id,
                    "task_id": c.task_id,
                    "title": c.title or "Chapter",
                    "project_title": _ptitle.get(c.task_id, "Project"),
                    "editor_name": _staff.get(getattr(c, "editor_id", None), ""),
                    "edited_link": (getattr(c, "edited_link", "") or ""),
                    "teacher_review_status": (getattr(c, "edit_review_status", "") or ""),
                })
    except Exception:
        pass
    # pending (not yet approved) first, then most recent
    out.sort(key=lambda d: ((d.get("teacher_review_status") == "approved"), -(d.get("id") or 0)))
    return {"videos": out}


@router.get("/tasks/{tid}/review-chat")
def teacher_review_chat_get(tid: int, db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    from video_tasks import _task_chat
    return _task_chat(db, current_user, "teacher", tid, "review", "read")


@router.post("/tasks/{tid}/review-chat")
def teacher_review_chat_add(tid: int, payload: dict = Body(...),
                            db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    from video_tasks import _task_chat
    return _task_chat(db, current_user, "teacher", tid, "review", "send", payload)


@router.post("/tasks/{tid}/review-chat-ping")
def teacher_review_chat_ping(tid: int, payload: dict = Body(default={}), db: Session = Depends(get_db),
                             current_user=Depends(get_teacher)):
    from video_tasks import _task_chat
    return _task_chat(db, current_user, "teacher", tid, "review", "ping", payload)


@router.post("/tasks/{tid}/review-changes")
def teacher_review_changes(tid: int, payload: dict = Body(default={}),
                           db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    """Teacher wants changes in the edited video. Marks the review as 'changes' and opens the
    chat with the editor. The video STAYS in QC — the PM formally decides the send-back."""
    import production_core as _pc
    from video_tasks import _review_chat_add
    tp = get_teacher_profile(current_user, db)
    t = _teacher_review_task(db, tp, tid)
    if t.lifecycle != "qc_pending":
        raise HTTPException(400, "This video is not available for review right now")
    note = (payload.get("message") or payload.get("note") or "").strip()
    imgs = payload.get("images") or []
    t.teacher_review_status = "changes"
    t.teacher_reviewer_name = getattr(current_user, "name", "") or ""
    # drop any earlier approval stamp — teacher now wants changes
    t.teacher_reviewed_at = None
    t.teacher_reviewed_by = None
    # seed the review chat with the teacher's change note + screenshots (if any)
    if note or imgs:
        _review_chat_add(db, current_user, tid, (note or "Changes requested — details in chat."),
                         imgs, "teacher")
    try:
        # lifecycle stays qc_pending, so log the event directly (set_state skips same-state)
        _pc.log_event(db, t, current_user, "teacher_review_changes", meta={"note": (note or "")[:200]})
    except Exception:
        pass
    # notify editor + PMs
    try:
        from models import ProductionStaffProfile as _PSP
        _snip = (note or "Changes requested")[:140]
        if t.editor_id:
            sp = db.query(_PSP).filter(_PSP.id == t.editor_id).first()
            if sp and sp.user_id:
                _pc.notify(db, sp.user_id, "Teacher wants changes",
                           f'{getattr(current_user, "name", "Teacher")} on "{t.title}": {_snip}',
                           "video_review", link=str(tid))
        _pc.notify_pms(db, "Teacher wants changes in a video",
                       f'{getattr(current_user, "name", "Teacher")} on "{t.title}": {_snip}',
                       "video_review", link=str(tid))
    except Exception:
        pass
    db.commit()
    return {"ok": True, "teacher_review_status": t.teacher_review_status}


@router.post("/tasks/{tid}/review-approve")
def teacher_review_approve(tid: int, payload: dict = Body(...),
                           db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    """Teacher approves the edited video. A note about the edit is MANDATORY. This unlocks
    the PM's approve+date step (any one creator/collab teacher's approval is enough)."""
    import production_core as _pc
    tp = get_teacher_profile(current_user, db)
    t = _teacher_review_task(db, tp, tid)
    if t.lifecycle != "qc_pending":
        raise HTTPException(400, "This video is not available for review right now")
    note = (payload.get("note") or payload.get("message") or "").strip()
    if not note:
        raise HTTPException(400, "Please write a note about the editing before approving")
    # optional 1-5 star rating for the edit
    _rating = None
    try:
        _rv = int(payload.get("rating") or 0)
        if 1 <= _rv <= 5:
            _rating = _rv
    except Exception:
        _rating = None
    _tname = getattr(current_user, "name", "") or "Teacher"
    t.teacher_review_status = "approved"
    t.teacher_review_note = note
    t.teacher_review_rating = _rating
    t.teacher_reviewed_at = datetime.utcnow()
    t.teacher_reviewed_by = getattr(current_user, "id", None)
    t.teacher_reviewer_name = _tname
    try:
        # lifecycle stays qc_pending, so log the event directly (set_state skips same-state)
        _pc.log_event(db, t, current_user, "teacher_review_approved",
                      meta={"note": note[:200], "rating": _rating})
    except Exception:
        pass
    _stars = ("★" * _rating + "☆" * (5 - _rating)) if _rating else ""
    try:
        _pc.notify_pms(db, "Teacher approved a video",
                       f'{_tname} approved "{t.title}"{(" " + _stars) if _stars else ""}: {note[:110]}',
                       "video_review", link=str(tid))
    except Exception:
        pass
    # notify the editor — who rated their edit, how many stars, and the remark (motivation)
    try:
        from models import ProductionStaffProfile as _PSP
        if t.editor_id:
            sp = db.query(_PSP).filter(_PSP.id == t.editor_id).first()
            if sp and sp.user_id:
                _msg = (f'{_tname} rated your edit {_stars} ({_rating}/5)' if _rating
                        else f'{_tname} approved your edit')
                _pc.notify(db, sp.user_id, "Teacher reviewed your edit",
                           f'{_msg} — "{note[:110]}"', "video_review", link=str(tid))
    except Exception:
        pass
    db.commit()
    return {"ok": True, "teacher_review_status": t.teacher_review_status,
            "teacher_review_note": t.teacher_review_note,
            "teacher_review_rating": t.teacher_review_rating,
            "teacher_reviewer_name": t.teacher_reviewer_name}


# ==================== TEACHER RECORDING FEEDBACK (Editor -> Teacher): view, acknowledge, trends ====================
def _teacher_owns_task(db, tp, t):
    """The teacher is the creator or a verified collaborator of this task/project."""
    if not t:
        return False
    try:
        from video_tasks import _collab_all_ids as _cai
        ids = _cai(t) or []
        if ids:
            return tp.id in ids
    except Exception:
        pass
    return getattr(t, "teacher_id", None) == tp.id


@router.get("/recording-feedback")
def teacher_get_recording_feedback(task_id: int = 0, chapter_id: int = 0,
                                   db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    """The editor's recording feedback for a video the teacher owns. Backend-enforced access —
    unrelated teachers can't read another teacher's feedback by guessing numeric ids."""
    import production_core as _pc
    from models import VideoTask as _VT, VideoTaskChapter as _VC
    tp = get_teacher_profile(current_user, db)
    ctx = {}
    if chapter_id:
        c = db.query(_VC).filter(_VC.id == chapter_id).first()
        if not c:
            raise HTTPException(404, "Not found")
        t = db.query(_VT).filter(_VT.id == c.task_id).first()
        if not _teacher_owns_task(db, tp, t):
            raise HTTPException(403, "You don't have access to this feedback")
        row = _pc.get_active_recording_feedback(db, chapter_id=chapter_id)
        ctx = {"video_title": c.title or "", "project_title": (t.title or t.subject or "Project") if t else "",
               "is_chapter": True}
    else:
        t = db.query(_VT).filter(_VT.id == task_id).first()
        if not _teacher_owns_task(db, tp, t):
            raise HTTPException(403, "You don't have access to this feedback")
        row = _pc.get_active_recording_feedback(db, video_task_id=task_id)
        ctx = {"video_title": (t.title or "") if t else "", "is_chapter": False}
    # premium header: the editor's photo + name (fetched on-demand only, never bloats list payloads)
    if row is not None and getattr(row, "editor_id", None):
        try:
            from models import ProductionStaffProfile as _SP, User as _U
            sp = db.query(_SP).filter(_SP.id == row.editor_id).first()
            if sp:
                ctx["editor_photo"] = sp.photo_b64 or ""
                u = db.query(_U).filter(_U.id == sp.user_id).first()
                ctx["editor_name"] = (u.name if u else "") or ""
                ctx["editor_role"] = "Video Editor"
        except Exception:
            pass
    return {"feedback": _pc.recording_feedback_out(db, row), "context": ctx}


@router.post("/recording-feedback/acknowledge")
def teacher_ack_recording_feedback(payload: dict = Body(...),
                                   db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    import production_core as _pc
    from models import TeacherRecordingFeedback as _FB, VideoTask as _VT
    tp = get_teacher_profile(current_user, db)
    row = None
    fid = 0
    try:
        fid = int(payload.get("feedback_id") or 0)
    except Exception:
        fid = 0
    if fid:
        row = db.query(_FB).filter(_FB.id == fid).first()
    if row is None:
        if payload.get("chapter_id"):
            row = _pc.get_active_recording_feedback(db, chapter_id=int(payload.get("chapter_id")))
        elif payload.get("task_id"):
            row = _pc.get_active_recording_feedback(db, video_task_id=int(payload.get("task_id")))
    if row is None:
        raise HTTPException(404, "Feedback not found")
    t = db.query(_VT).filter(_VT.id == row.video_task_id).first()
    if not _teacher_owns_task(db, tp, t):
        raise HTTPException(403, "You don't have access to this feedback")
    if not row.acknowledged_at:
        row.acknowledged_at = datetime.utcnow()
        row.acknowledged_by = getattr(current_user, "id", None)
        db.commit()
    return {"ok": True, "acknowledged": True, "acknowledged_at": _pc._dt(row.acknowledged_at)}


@router.get("/recording-feedback/my-trends")
def teacher_recording_trends(db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    """The teacher's own private recording-improvement trends. No public ranking/leaderboard;
    shows N/A below a minimum sample so a couple of subjective ratings aren't over-read."""
    import production_core as _pc, json as _j
    from collections import Counter
    from models import TeacherRecordingFeedback as _FB
    tp = get_teacher_profile(current_user, db)
    rows = (db.query(_FB).filter(_FB.teacher_id == tp.id, _FB.is_active == True)
            .order_by(_FB.created_at.asc()).all())
    n = len(rows)
    MIN = 3
    if n < MIN:
        return {"enough": False, "min_sample": MIN, "count": n}
    overalls = [r.overall_rating for r in rows if r.overall_rating is not None]
    avg = round(sum(overalls) / len(overalls), 2) if overalls else None
    cnt = Counter()
    for r in rows:
        for tg in _j.loads(r.issue_tags_json or "[]"):
            if tg != "no_major_issues":
                cnt[tg] += 1
    top = [{"tag": k, "label": _pc._REC_FB_TAG_LABELS.get(k, k), "count": v} for k, v in cnt.most_common(5)]
    recent = [{"overall": r.overall_rating, "at": _pc._dt(r.created_at)} for r in rows[-8:]]
    improvement = None
    if len(overalls) >= 6:
        improvement = round((sum(overalls[-3:]) / 3.0) - (sum(overalls[-6:-3]) / 3.0), 2)
    return {"enough": True, "count": n, "average": avg, "top_issues": top,
            "recent": recent, "improvement": improvement}


# ==================== CREATIVE EDITING BRIEF (teacher authors / views their own) ====================
@router.get("/creative-brief")
def teacher_get_creative_brief(task_id: int = 0, chapter_id: int = 0,
                               db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    import production_core as _pc
    from models import VideoTask as _VT, VideoTaskChapter as _VC
    tp = get_teacher_profile(current_user, db)
    if chapter_id:
        c = db.query(_VC).filter(_VC.id == chapter_id).first()
        if not c:
            raise HTTPException(404, "Not found")
        t = db.query(_VT).filter(_VT.id == c.task_id).first()
        if not _teacher_owns_task(db, tp, t):
            raise HTTPException(403, "You don't have access to this brief")
        row = _pc.get_active_creative_brief(db, chapter_id=chapter_id)
        ctx = {"video_title": c.title or "", "project_title": (t.title or t.subject or "Project") if t else "",
               "is_chapter": True, "editor_assigned": bool(getattr(c, "editor_id", None))}
    else:
        t = db.query(_VT).filter(_VT.id == task_id).first()
        if not _teacher_owns_task(db, tp, t):
            raise HTTPException(403, "You don't have access to this brief")
        row = _pc.get_active_creative_brief(db, video_task_id=task_id)
        ctx = {"video_title": (t.title or "") if t else "", "is_chapter": False,
               "editor_assigned": bool(getattr(t, "editor_id", None))}
    return {"brief": _pc.creative_brief_out(db, row), "context": ctx}


@router.post("/creative-brief")
def teacher_save_creative_brief(payload: dict = Body(...),
                                db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    import production_core as _pc
    from models import VideoTask as _VT, VideoTaskChapter as _VC
    tp = get_teacher_profile(current_user, db)
    chapter_id = int(payload.get("chapter_id") or 0)
    task_id = int(payload.get("task_id") or 0)
    _author = getattr(current_user, "name", "") or "Teacher"
    if chapter_id:
        c = db.query(_VC).filter(_VC.id == chapter_id).first()
        if not c:
            raise HTTPException(404, "Not found")
        t = db.query(_VT).filter(_VT.id == c.task_id).first()
        if not _teacher_owns_task(db, tp, t):
            raise HTTPException(403, "Not allowed")
        _title = (c.title or (t.title if t else "") or "")
        _exist = _pc.get_active_creative_brief(db, chapter_id=c.id) is not None
        # editor_staff_id=None here: we send the stakeholder notifications ourselves (admins + PMs + editor)
        row, changed = _pc.attach_creative_brief(
            db, "project_chapter", c.task_id, c.id, current_user, "teacher", payload,
            task_for_timeline=t, editor_started=_pc.creative_editor_started_chapter(c),
            editor_staff_id=None, title=_title)
        if row is not None and changed:
            _pc.notify_brief_stakeholders(db, "project_chapter", c.task_id, c.id,
                                          getattr(c, "editor_id", None), _author, _title, is_update=_exist)
    else:
        t = db.query(_VT).filter(_VT.id == task_id).first()
        if not _teacher_owns_task(db, tp, t):
            raise HTTPException(403, "Not allowed")
        _title = (t.title or "")
        _exist = _pc.get_active_creative_brief(db, video_task_id=t.id) is not None
        row, changed = _pc.attach_creative_brief(
            db, "task", t.id, None, current_user, "teacher", payload,
            task_for_timeline=t, editor_started=_pc.creative_editor_started_task(t),
            editor_staff_id=None, title=_title)
        if row is not None and changed:
            _pc.notify_brief_stakeholders(db, "task", t.id, None,
                                          getattr(t, "editor_id", None), _author, _title, is_update=_exist)
    db.commit()
    return {"ok": True, "changed": bool(changed), "brief": _pc.creative_brief_out(db, row)}


@router.get("/perf-history")
def teacher_perf_history(db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    """Phase 8: available months (current + frozen past) — leaderboard month selector."""
    import perf_engine as _pe
    return _pe.history_months(db)


@router.get("/perf-board")
def teacher_perf_board(month: str = "", db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    """Phase 5: full premium leaderboard (ranked, 8-component, rank-change) — teachers
    bhi dekh sakte hain (spec Part 29)."""
    import perf_engine as _pe
    try:
        res = _pe.compute(db, month)
        # TP22: viewer ka apna teacher_id board response me hi de do — frontend ko alag
        # /my-rank call (jo ek aur poora team-ranking compute karta tha) ki zaroorat na pade.
        try:
            tp = _teacher_report_profile(db, current_user)
            if isinstance(res, dict):
                res["me_teacher_id"] = (tp.id if tp else None)
        except Exception:
            pass
        return res
    except Exception as _e:
        try:
            db.rollback()
        except Exception:
            pass
        import traceback as _tb; _tb.print_exc()
        # TP20: fail ko empty-month se alag karo, par raw DB text client ko mat bhejo
        # (trace server log me hai). Frontend is 'error' flag par retryable UI dikhata hai.
        return {"month": month or "", "frozen": False, "weights": {},
                "team_avg_workload_units": 0, "results": [], "error": "compute_failed"}


@router.get("/my-activity")
def teacher_my_activity(limit: int = 30, db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    """Teacher ke apne timetable actions ka log (timing change / delete / reschedule)."""
    import perf_engine as _pe
    tp = get_teacher_profile(current_user, db)
    return _pe.teacher_activity_rows(db, tp.id, limit)


@router.get("/monthly-targets")
def teacher_monthly_targets(month: str = "", db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    """Phase 3: multi-subject monthly performance — overall + per-subject expandable
    breakdown + vs previous month (real data)."""
    import perf_engine as _pe
    tp = get_teacher_profile(current_user, db)
    return _pe.monthly_targets(db, tp, month)


@router.get("/perf-score")
def teacher_perf_score(month: str = "", db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    """Phase 2: logged-in teacher ka apna month-scoped performance breakdown
    (overall + 8 components + workload + video initiative). 'Why am I this rank' ka data."""
    import perf_engine as _pe
    tp = get_teacher_profile(current_user, db)
    return _pe.compute_one(db, tp, month)


@router.get("/performance")
def teacher_performance(db: Session = Depends(get_db), current_user=Depends(get_teacher), summary: bool = False):
    from models import TimetableEntry, Material
    from sqlalchemy import or_
    tp = _teacher_report_profile(db, current_user)
    subs = tp.subjects or []
    if summary:
        tt = TimetableEntry
        q = db.query(tt.teacher_id, tt.part, tt.class_name, tt.subject, tt.completed).filter(
            tt.subject.in_(subs), or_(tt.status == None, tt.status != "pending"), tt.entry_type == "chapter")
        assigned = _class_filter(tp, q) if subs else []
        counts = _teacher_material_counts(db, subs)
        return {"classes_assigned": len(assigned),
                "classes_completed": sum(1 for row in assigned if row.completed),
                "dpp_uploaded": counts.get("dpp", 0),
                "materials_uploaded": counts.get("notes", 0) + counts.get("other", 0),
                "tests_created": counts.get("test", 0)}
    classes = db.query(TimetableEntry).filter(TimetableEntry.subject.in_(subs),
        or_(TimetableEntry.status == None, TimetableEntry.status != "pending"),
        TimetableEntry.entry_type == "chapter").all() if subs else []
    classes = _class_filter(tp, classes)   # teacher ki class hi (dual-class merge na ho)
    completed = [c for c in classes if getattr(c, "completed", False)]
    mats = db.query(Material).options(defer(Material.content_b64)).filter(Material.subject.in_(subs)).all() if subs else []
    dpp_count = sum(1 for m in mats if m.material_type == "dpp")
    notes_count = sum(1 for m in mats if m.material_type in ("notes", "other"))
    test_count = sum(1 for m in mats if m.material_type == "test")
    # monthly completed (last 6 months)
    from collections import OrderedDict
    today = ist_today()
    months = OrderedDict()
    for i in range(5, -1, -1):
        y = today.year; mo = today.month - i
        while mo <= 0:
            mo += 12; y -= 1
        months[f"{y}-{mo:02d}"] = 0
    for c in completed:
        if c.completed_at:
            key = f"{c.completed_at.year}-{c.completed_at.month:02d}"
            if key in months:
                months[key] += 1
    monthly = [{"month": k, "count": v} for k, v in months.items()]
    # recent activity (completions + uploads)
    acts = []
    for c in completed:
        if c.completed_at:
            acts.append({"type": "class", "text": f"Completed {c.subject} — {c.topic_covered or c.chapter or ''}", "at": c.completed_at})
    for m in mats:
        if m.created_at:
            acts.append({"type": m.material_type, "text": f"Uploaded {m.material_type.upper()}: {m.title or m.chapter or m.subject}", "at": m.created_at})
    acts.sort(key=lambda x: x["at"], reverse=True)
    recent = [{"type": a["type"], "text": a["text"], "at": str(a["at"])[:16]} for a in acts[:12]]
    return {
        "classes_assigned": len(classes), "classes_completed": len(completed),
        "dpp_uploaded": dpp_count, "materials_uploaded": notes_count, "tests_created": test_count,
        "monthly": monthly, "recent": recent
    }

# ===== TEACHER: MATERIAL ANALYTICS (views/downloads per material) =====
@router.get("/material-analytics")
def teacher_material_analytics(db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    from models import Material, MaterialView
    from sqlalchemy import func as _f
    tp = get_teacher_profile(current_user, db)
    subs = tp.subjects or []
    mats = db.query(Material).options(defer(Material.content_b64)).filter(Material.subject.in_(subs),
        Material.material_type.in_(["notes", "dpp", "test", "other"])).order_by(Material.created_at.desc()).all() if subs else []
    out = []
    for m in mats:
        viewed = db.query(_f.count(_f.distinct(MaterialView.student_id))).filter(MaterialView.material_id == m.id).scalar() or 0
        downloads = db.query(_f.count(MaterialView.id)).filter(MaterialView.material_id == m.id, MaterialView.action == "download").scalar() or 0
        out.append({
            "id": m.id, "type": m.material_type, "category": m.category,
            "title": m.title or m.chapter or m.subject, "subject": m.subject,
            "upload_date": str(m.created_at)[:10] if m.created_at else None,
            "students_viewed": viewed, "downloads": downloads,
            "approval_status": getattr(m, "approval_status", "approved") or "approved",
        })
    return out

# ===== TEACHER: STUDENT ENGAGEMENT =====
def _directory_activity(match, subject, class_name, cls, codes):
    """Count only interactions with a course shared by the teacher and learner."""
    from subject_identity import normalize_class
    explicit = normalize_class(class_name)
    if explicit and explicit != cls:
        return None
    course = match.catalog.resolve(subject, cls)
    if course and course["code"] in codes:
        return match.catalog.display(course)
    return None


@router.get("/student-engagement")
def teacher_student_engagement(db: Session = Depends(get_db), current_user=Depends(get_teacher),
                               page: int = 0, size: int = 30, cls: str = ""):
    from models import Material as M, MaterialView as V, StudentProfile as S, DppPack, DppAnswer
    from sqlalchemy.orm import aliased
    from sqlalchemy import literal, case
    tp = _teacher_directory_scope(current_user, db)
    if not _teacher_sees_students(tp, db):
        raise HTTPException(403, "My Students access not enabled for you.")
    match = _teacher_directory_matcher(tp, db)
    want_cls = _directory_level(cls)
    students = {}
    if match.owned:
        candidates = _directory_students(db, User.name)
        if page <= 0:
            candidates = candidates.add_columns(S.phone)
        for sp in candidates.yield_per(1000):
            level, subjects = match(sp)
            if subjects and (not want_cls or want_cls == level):
                students[sp.id] = (sp, level, subjects, {s["code"] for s in subjects})

    # A single grouped result per student/course/type across the old Materials
    # workflow and the current DPP and exam tables. No answer or PDF contents.
    paper = aliased(M)
    totals = {}
    ids = list(students)
    # Each of the four SELECTs binds the same IDs. Bound the combined statement
    # below both the 32K parameter ceiling and older SQLite's 999-variable limit.
    chunk_size = 6000
    dialect = db.get_bind().dialect
    if dialect.name == "sqlite" and (dialect.server_version_info or ()) < (3, 32, 0):
        chunk_size = 200
    for start in range(0, len(ids), chunk_size):
        chunk = ids[start:start+chunk_size]

        def activity(model, owner, ref, when, kind, count, *filters):
            group = [model.student_id, owner.subject, owner.class_name]
            if isinstance(kind, str):
                kind = literal(kind)
            else:
                group.append(kind)
            return (db.query(model.student_id, owner.subject, owner.class_name, kind,
                             count, func.max(when))
                    .join(owner, owner.id == ref)
                    .filter(model.student_id.in_(chunk), *filters)
                    .group_by(*group))

        legacy = activity(M, paper, M.parent_id, M.created_at, paper.material_type,
                          func.count(func.distinct(M.parent_id)), M.material_type == "answer",
                          paper.material_type.in_(("test", "dpp")))
        downloads = activity(V, M, V.material_id, V.created_at, "download",
                             func.count(case((V.action == "download", 1))))
        dpps = activity(DppAnswer, DppPack, DppAnswer.pack_id, DppAnswer.submitted_at,
                        "dpp", func.count(func.distinct(DppAnswer.pack_id)),
                        DppAnswer.submitted_at.isnot(None))
        exams = activity(ExamAttempt, Exam, ExamAttempt.exam_id, ExamAttempt.submitted_at,
                         "test", func.count(func.distinct(ExamAttempt.exam_id)),
                         ExamAttempt.submitted_at.isnot(None))
        for sid, subject, level, kind, count, last in legacy.union_all(downloads, dpps, exams):
            _, scls, _, codes = students[sid]
            if not _directory_activity(match, subject, level, scls, codes):
                continue
            info = totals.setdefault(sid, {"dpp": 0, "test": 0, "download": 0, "at": None})
            info[kind] += count
            if last and (not info["at"] or info["at"] < last):
                info["at"] = last

    def order(sid):
        info = totals.get(sid, {})
        return (-sum(info.get(k, 0) for k in ("dpp", "test", "download")),
                (students[sid][0].name or "").casefold(), sid)

    ids.sort(key=order)
    if page > 0:
        size = max(1, min(size, 100))
        page = min(page, max(1, (len(ids) + size - 1)//size))
        ids = ids[(page-1)*size:page*size]
    out = []
    for sid in ids:
        sp, level, subjects, _ = students[sid]
        info = totals.get(sid, {})
        record = {"id": sid, "name": sp.name or "Student",
                  "subjects": [match.catalog.display(s) for s in subjects], "class_level": level,
                  "dpp_completed": info.get("dpp", 0), "tests_completed": info.get("test", 0),
                  "material_downloads": info.get("download", 0),
                  "last_active": str(info["at"])[:16] if info.get("at") else None}
        if page <= 0:
            record["phone"] = sp.phone
        out.append(record)
    if page > 0:
        return {"total": len(students), "page": page, "size": size, "students": out}
    return out


@router.get("/student-downloads/{student_id}")
def teacher_student_downloads(student_id: int, db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    """Apply the same course and class checks as the engagement totals."""
    from models import Material, MaterialView, StudentProfile as S
    tp = _teacher_directory_scope(current_user, db)
    if not _teacher_sees_students(tp, db):
        raise HTTPException(403, "My Students access not enabled for you.")
    match = _teacher_directory_matcher(tp, db)
    sp = _directory_students(db, User.name).filter(S.id == student_id).first()
    level, subjects = match(sp) if sp else ("", [])
    if not subjects:
        raise HTTPException(403, "This student is not in your subjects.")
    codes = {s["code"] for s in subjects}
    views = (db.query(Material.title, Material.filename, Material.chapter, Material.material_type,
                      Material.subject, Material.part, Material.class_name, MaterialView.created_at)
             .join(MaterialView, MaterialView.material_id == Material.id)
             .filter(MaterialView.student_id == student_id, MaterialView.action == "download")
             .order_by(MaterialView.created_at.desc()))
    items = []
    for m in views:
        subject = _directory_activity(match, m.subject, m.class_name, level, codes)
        if subject:
            items.append({"title": m.title or m.filename or m.chapter or "Material",
                          "type": (m.material_type or "").upper(), "subject": subject,
                          "chapter": m.chapter or "", "part": m.part or "",
                          "class_name": m.class_name or "",
                          "downloaded_at": str(m.created_at)[:16] if m.created_at else ""})
    return {"student_name": sp.name or "Student", "downloads": items}



# ===================== EXAM / TEST ENGINE (teacher) =====================

# ---- exam engine: lazy column migration + helpers (safe to call anywhere) ----
_EXAM_COLS_READY = False

def _ensure_exam_columns(db):
    """Add scheduled_at / attempted / skipped columns on first use (MySQL/Postgres/SQLite).
    Runs once per process; every ALTER is best-effort so existing databases upgrade themselves."""
    global _EXAM_COLS_READY
    if _EXAM_COLS_READY:
        return
    from sqlalchemy import text as _text
    stmts = [
        ("ALTER TABLE exams ADD COLUMN scheduled_at DATETIME NULL",
         "ALTER TABLE exams ADD COLUMN scheduled_at TIMESTAMP NULL"),
        ("ALTER TABLE exam_attempts ADD COLUMN attempted JSON NULL",
         "ALTER TABLE exam_attempts ADD COLUMN attempted TEXT NULL"),
        ("ALTER TABLE exam_attempts ADD COLUMN skipped JSON NULL",
         "ALTER TABLE exam_attempts ADD COLUMN skipped TEXT NULL"),
        ("ALTER TABLE exam_questions ADD COLUMN alt_image_b64 LONGTEXT NULL",
         "ALTER TABLE exam_questions ADD COLUMN alt_image_b64 TEXT NULL"),
        ("ALTER TABLE exams ADD COLUMN class_name VARCHAR(50) NULL",
         "ALTER TABLE exams ADD COLUMN class_name TEXT NULL"),
        ("ALTER TABLE exams ADD COLUMN batch_id INTEGER NULL",
         "ALTER TABLE exams ADD COLUMN batch_id INT NULL"),
        ("ALTER TABLE exam_attempts ADD COLUMN reupload_allowed BOOLEAN DEFAULT 0",
         "ALTER TABLE exam_attempts ADD COLUMN reupload_allowed INTEGER DEFAULT 0"),
        ("ALTER TABLE exam_attempts ADD COLUMN reupload_remark TEXT NULL",
         "ALTER TABLE exam_attempts ADD COLUMN reupload_remark TEXT NULL"),
        # public shareable MCQ test (Google-Form style link)
        ("ALTER TABLE exams ADD COLUMN public_token VARCHAR(40) NULL",
         "ALTER TABLE exams ADD COLUMN public_token TEXT NULL"),
        ("ALTER TABLE exams ADD COLUMN public_enabled BOOLEAN DEFAULT 0",
         "ALTER TABLE exams ADD COLUMN public_enabled INTEGER DEFAULT 0"),
        ("ALTER TABLE exams ADD COLUMN public_fields VARCHAR(200) NULL",
         "ALTER TABLE exams ADD COLUMN public_fields TEXT NULL"),
        ("ALTER TABLE exams ADD COLUMN public_field_config TEXT NULL",
         "ALTER TABLE exams ADD COLUMN public_field_config TEXT NULL"),
        ("ALTER TABLE exams ADD COLUMN public_views INTEGER DEFAULT 0",
         "ALTER TABLE exams ADD COLUMN public_views INTEGER DEFAULT 0"),
        # FIX: exam_drafts.data purani MySQL table me TEXT (64KB) tha -> bilingual 200-MCQ draft
        # usme nahi samaata tha ("Data too long for column 'data'"). LONGTEXT (4GB) me upgrade karo.
        # (SQLite me MODIFY nahi hota aur wahan koi length-limit bhi nahi -> SELECT 1 harmless no-op.)
        ("ALTER TABLE exam_drafts MODIFY data LONGTEXT",
         "SELECT 1"),
    ]
    # A new worker normally sees an already-upgraded database. Avoid issuing
    # dozens of failing DDL statements or unnecessarily rebuilding exam_drafts.
    from sqlalchemy import inspect as _inspect
    columns = {}
    dialect = db.get_bind().dialect.name
    for group in stmts:
        parts = group[0].split()
        table = parts[2]
        if table not in columns:
            try:
                columns[table] = {c["name"]: c["type"] for c in _inspect(db.connection()).get_columns(table)}
            except Exception:
                db.rollback()
                columns[table] = {}
        if parts[3] == "ADD" and parts[5] in columns[table]:
            continue
        if parts[3] == "MODIFY":
            if dialect not in ("mysql", "mariadb") or str(columns[table].get("data", "")).upper() == "LONGTEXT":
                continue
        for s in group:
            try:
                db.execute(_text(s))
                db.commit()
                break
            except Exception:
                db.rollback()
    _EXAM_COLS_READY = True


def _exam_parse_dt(v):
    """Parse an ISO-ish datetime from the portal; returns None on failure."""
    if not v:
        return None
    if isinstance(v, datetime):
        return v
    s = str(v).strip()
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is not None:
            dt = dt.astimezone(_ep.IST).replace(tzinfo=None)
        return dt
    except Exception:
        pass
    for fmt in ("%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(s[:19], fmt)
        except Exception:
            continue
    return None


def _copy_target_batches(payload):
    """Copy-to-batch ke target batch ids. `batch_ids` (list) preferred (multi-batch copy — e.g.
    Data Entry jaisa subject saare batches me), warna single `batch_id`. Sirf valid non-zero ids."""
    out = []
    _bids = payload.get("batch_ids")
    if isinstance(_bids, list):
        for x in _bids:
            try:
                v = int(x)
            except Exception:
                v = 0
            if v and v not in out:
                out.append(v)
    if not out:
        single = payload.get("batch_id")
        try:
            v = int(single) if single not in (None, "", 0, "0") else 0
        except Exception:
            v = 0
        if v:
            out = [v]
    return out


def _create_target_batches(payload):
    """Naya content (test/DPP/extra-class) create ke target batch ids. batch_ids (list) -> [ids];
    kuch na chuna ho -> [None] (global, backward compatible). Multi-batch create ke liye."""
    out = _copy_target_batches(payload)
    return out if out else [None]


def _batch_ids_from_str(s):
    """Comma-separated batch ids (multipart form field) -> [ids]; khaali -> [None] (global)."""
    out = []
    for part in (s or "").split(","):
        part = (part or "").strip()
        if not part:
            continue
        try:
            v = int(part)
        except Exception:
            v = 0
        if v and v not in out:
            out.append(v)
    return out or [None]


def _name_honorific(name, gender):
    """Teacher ka naam + gender-based honorific (professional): female -> Ma'am, male -> Sir.
    Gender unknown ho to sirf naam (galat honorific na lage)."""
    nm = (name or "Teacher").strip()
    g = (gender or "").strip().lower()
    if g.startswith("f"):
        return nm + " Ma'am"
    if g.startswith("m"):
        return nm + " Sir"
    return nm


def _cls_digits_t(x):
    import re as _r
    m = _r.search(r"(\d{1,2})", str(x or ""))
    return m.group(1) if m else ""


def _notify_new_content(db, batch_id, subject, teacher_name, kind, exam_id=None,
                        class_name=None, gender=None):
    """kind: 'dpp' | 'test'. Notify the right students (correct CLASS only) in professional English.
    Fix: pehle ek GLOBAL (no-batch) test har class ke 'English' students ko chala jaata tha ->
    Class 10 ki English test Class 12 ko bhi dikhti thi (teacher merging). Ab test/DPP ki apni CLASS
    ke students ko hi jaata hai. Naam ke aage Sir/Ma'am, aur text saaf English me."""
    try:
        from models import StudentProfile, StudentBatch, Exam as _Exam
        subj = (subject or "").strip()
        if not subj:
            return
        nk = _subj_norm(subj)
        label = "DPP" if kind == "dpp" else "Test"
        ntype = "new_dpp" if kind == "dpp" else "new_test"
        disp = _name_honorific(teacher_name, gender)
        # class scope: exam se (ya seedhe class_name se) nikaalo -> sirf usi class ke students
        _cls = class_name
        if exam_id and not _cls:
            try:
                _ex = db.query(_Exam).filter(_Exam.id == exam_id).first()
                _cls = getattr(_ex, "class_name", "") if _ex else ""
            except Exception:
                _cls = ""
        want_cls = _cls_digits_t(_cls or "")
        title = "\U0001F4DD New %s: %s" % (label, subj)
        body = "%s has posted a new %s %s. Tap to view." % (disp, subj, ("DPP" if kind == "dpp" else "test"))
        if batch_id:
            ids = set()
            try:
                for (sid,) in db.query(StudentBatch.student_id).filter(StudentBatch.batch_id == batch_id).all():
                    ids.add(sid)
            except Exception:
                pass
            try:
                for (sid,) in db.query(StudentProfile.id).filter(StudentProfile.batch_id == batch_id).all():
                    ids.add(sid)
            except Exception:
                pass
            if not ids:
                return
            sps = db.query(StudentProfile).options(defer(StudentProfile.photo_b64)).filter(StudentProfile.id.in_(list(ids))).all()
        else:
            sps = db.query(StudentProfile).options(defer(StudentProfile.photo_b64)).all()
        # BUG FIX: ek test jo EXPLICITLY ek batch ke liye bheja gaya hai, uska notification us
        # batch ke SABHI students ko jaana chahiye (chahe unke apne subject list me ye subject na
        # ho) — kyunki teacher ne poore batch ko target kiya. Ye visibility fix se consistent hai.
        # Global content (batch_id None) hamesha subject-scoped rehta hai.
        _notify_whole_batch = bool(batch_id) and kind == "test"
        for sp in sps:
            if not sp.user:
                continue
            # CLASS scope: agar content kisi ek class ka hai to sirf usi class ke students ko
            # (Class 10 ki English test Class 12 ko na jaaye). Student ki class pata na ho to bhejo.
            if want_cls:
                s_cls = _cls_digits_t(getattr(sp, "class_level", "") or getattr(sp, "class_name", "") or "")
                if s_cls and s_cls != want_cls:
                    continue
            if _notify_whole_batch or (sp.subjects and nk in {_subj_norm(x) for x in sp.subjects}):
                notify(db, sp.user_id, title, body, ntype)
        db.commit()
    except Exception:
        db.rollback()

def _bg_notify_new_content(exam_id, batch_id, subject, teacher_name, kind, class_name, gender):
    """Notification fan-out ko response ke BAAD background me chalao. Bade batch (100-200 students)
    me har student ko notify + push portal lookup request ke andar 40-50s le leta tha -> test create
    slow. Ab create turant return hota hai; notifications background me jaate hain."""
    from database import SessionLocal
    db = SessionLocal()
    try:
        _notify_new_content(db, batch_id, subject, teacher_name, kind,
                            exam_id=exam_id, class_name=class_name, gender=gender)
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass
    finally:
        try:
            db.close()
        except Exception:
            pass


def _parse_dur(v):
    """Test duration ko normalize: 0 / blank / invalid -> None (no time limit);
    positive int -> wahi. None matlab student jab chahe kar sakta hai, koi countdown nahi."""
    try:
        n = int(v)
    except Exception:
        return None
    return n if n > 0 else None


def _set_exam_slots(db, tp, copies, slot_ids, *, editing=False, previous_batch=None):
    """One explicit timetable ID per batch, in the same transaction as the test.
    A title, date or chapter alone cannot identify the right batch or its current run.
    """
    from models import TimetableEntry as T
    if not isinstance(slot_ids, (list, tuple)):
        slot_ids = str(slot_ids or "").split(",")
    if (len(slot_ids) > len(copies)
            or any(not re.fullmatch(r"[1-9][0-9]{0,9}", str(i).strip()) for i in slot_ids)):
        raise HTTPException(400, "Select one timetable entry per batch.")
    ids = [int(i) for i in slot_ids]
    if any(x.teacher_id != tp.id or not x.is_active or x.archive_gen_id is not None for x in copies.values()):
        raise HTTPException(409, "This test is no longer active.")
    slots = (db.query(T).options(defer(T.shift_plan)).filter(
        T.id.in_(ids), T.archive_gen_id.is_(None)).order_by(T.id).with_for_update().all()) if ids else []
    if len(slots) != len(ids):
        raise HTTPException(409, "The timetable has changed. Choose a current slot.")
    if len(_tt_running(db, slots)) != len(slots):
        raise HTTPException(409, "This slot is outside the current batch session.")
    selected = {}
    for slot in slots:
        bid = slot.batch_id
        ex = copies.get(bid)
        if (not ex or bid in selected or not _can_delete_schedule(tp, slot)
                or slot.status not in (None, "", "approved") or slot.mirror_of_id
                or not _tt_is_test_entry(slot) or not _subj_eq(ex.subject, slot.subject)
                or (ex.class_name and slot.class_name and _cls_digits_t(ex.class_name) != _cls_digits_t(slot.class_name))
                or ((slot.completed or slot.linked_test_id) and slot.linked_test_id != ex.id)):
            raise HTTPException(409, "Choose a pending test slot for the selected subject, class and batch.")
        selected[bid] = slot
    removed = 0
    if editing:
        # Unlink only the edited exam in its original batch. Never touch other
        # copies (including older sessions with the same exam title).
        ex = next(iter(copies.values()))
        previous = db.query(T).filter(T.linked_test_id == ex.id, T.batch_id == previous_batch,
            T.archive_gen_id.is_(None)).with_for_update().all()
        for slot in _tt_running(db, previous):
            if slot.id not in ids and _can_delete_schedule(tp, slot) and _tt_is_test_entry(slot):
                removed += 1
                slot.linked_test_id = None
                slot.completed = False
                slot.completed_at = None
    now = datetime.now()
    for bid, slot in selected.items():
        slot.linked_test_id = copies[bid].id
        slot.completed = True
        slot.completed_at = slot.completed_at or now
        if not (slot.topic_covered or "").strip():
            slot.topic_covered = (slot.chapter or "Test").strip()
    return len(selected) if ids else removed


def _reconcile_test_tt(db, tp, subjects=None):
    """Repair only explicit, still-active links. Guessing by chapter/date would
    silently reconnect a removed test or complete an unrelated restarted batch."""
    from models import TimetableEntry as T, Exam
    from sqlalchemy import or_
    names = subjects or list(_subj_scope_for(db, T, tp.subjects or []))
    if not names:
        return
    pending = db.query(T).join(Exam, T.linked_test_id == Exam.id).filter(
        T.subject.in_(names), T.archive_gen_id.is_(None), T.completed.isnot(True),
        or_(T.status.is_(None), T.status == "approved"),
        or_(T.teacher_id.is_(None), T.teacher_id == tp.id),
        Exam.teacher_id == tp.id, Exam.archive_gen_id.is_(None), Exam.is_active.is_(True),
        T.batch_id.isnot_distinct_from(Exam.batch_id)).all()
    changed = False
    for e in _tt_running(db, pending):
        if _tt_is_test_entry(e) and _can_delete_schedule(tp, e):
            e.completed = True
            e.completed_at = e.completed_at or datetime.now()
            changed = True
    if changed:
        db.commit()


@router.post("/exam")
def create_exam(payload: dict = Body(...), background_tasks: BackgroundTasks = None, db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    _ensure_exam_columns(db)
    tp = get_teacher_profile(current_user, db)
    qs = payload.get("questions") or []
    if not payload.get("title") or not qs:
        raise HTTPException(400, "Title and at least one question are required")
    ttype = payload.get("test_type", "subjective")
    total = sum(int(q.get("max_marks", 1) or 1) for q in qs)
    _subj_in = payload.get("subject", "")
    if _SR is not None and _subj_in:
        _subj_in = _SR.canon_display(_subj_in, payload.get("class_name"))
    _targets = _create_target_batches(payload)   # multi-batch: har chune batch ke liye alag test
    _cls_name = (payload.get("class_name") or "").strip()
    _chapter = payload.get("chapter")
    _medium = payload.get("medium", "English")
    _dur = _parse_dur(payload.get("duration_min"))
    _sched = _exam_parse_dt(payload.get("scheduled_at"))
    ex = None
    _made = []
    copies = {}
    for _tb in _targets:
        ex = Exam(teacher_id=tp.id, teacher_name=current_user.name,
                  subject=_subj_in, title=payload["title"],
                  chapter=_chapter, test_type=ttype,
                  class_name=_cls_name, medium=_medium,
                  total_marks=total, duration_min=(_dur or 0),
                  scheduled_at=_sched, batch_id=_tb)
        db.add(ex); db.flush()
        _ep.set_mode(db, ex, payload.get("schedule_mode"), new=True)
        for i, q in enumerate(qs, start=1):
            co = q.get("correct_option")
            opts_hi = q.get("options_hi") if ttype == "mcq" else None
            db.add(ExamQuestion(exam_id=ex.id, q_no=i,
                   question_text=q.get("question_text", ""),
                   max_marks=int(q.get("max_marks", 1) or 1),
                   model_answer=q.get("model_answer"),
                   options=q.get("options") if ttype == "mcq" else None,
                   correct_option=(str(co) if co not in (None, "") else None),
                   image_b64=_r2img(q.get("image_b64")),
                   question_text_hi=(q.get("question_text_hi") or None),
                   model_answer_hi=(q.get("model_answer_hi") or None),
                   options_hi=(opts_hi if opts_hi else None),
                   model_answer_image=_r2img(q.get("model_answer_image")),
                   alt_image_b64=_r2img(q.get("alt_image_b64")),
                   explanation=(q.get("explanation") or None),
                   explanation_hi=(q.get("explanation_hi") or None)))
        _made.append((ex.id, _tb))
        copies[_tb] = ex
    if payload.get("tt_connect"):
        _set_exam_slots(db, tp, copies, payload.get("tt_slot_ids") or payload.get("tt_slot_id"))
    db.commit()
    # Har target batch ke students ko notification — ab BACKGROUND me (create turant return ho).
    _gender = tp.gender
    _tname = current_user.name
    for _eid, _tb in _made:
        if background_tasks is not None:
            try:
                background_tasks.add_task(_bg_notify_new_content, _eid, _tb, _subj_in, _tname, "test", _cls_name, _gender)
                continue
            except Exception:
                pass
        try:
            _notify_new_content(db, _tb, _subj_in, _tname, "test", exam_id=_eid, class_name=_cls_name, gender=_gender)
        except Exception:
            pass
    # Bilingual Hindi is now filled on-demand by the portal (free). Paid Gemini
    # auto-translation is disabled to avoid API costs. (Function kept for manual use.)
    # Hindi/Bilingual test -> background me Hindi translate karo (subject-aware) taaki students ke
    # liye pehle se ready ho. English-only test par koi cost nahi. (Sirf missing fields bharta hai.)
    try:
        _m = (ex.medium or "").lower()
        if (_m.startswith("hi") or _m.startswith("bi") or _m.startswith("bo")) and background_tasks is not None:
            background_tasks.add_task(_bg_translate_exam, ex.id)
    except Exception:
        pass
    return {"id": ex.id, "total_marks": total, "questions": len(qs),
            "test_type": ttype, "medium": ex.medium,
            "scheduled_at": ex.scheduled_at.isoformat() if getattr(ex, "scheduled_at", None) else None}


def _exam_answers_unlock_at(ex):
    """PDF Mission 75: answers kab unlock — (schedule ya create) + duration."""
    from datetime import timedelta
    base = getattr(ex, "scheduled_at", None) or getattr(ex, "created_at", None)
    if not base:
        return None
    return base + timedelta(minutes=(ex.duration_min or 0))


def _pdf_paper_size(marks, questions):
    from exam_marks import MAX_Q, _number
    total = _number(marks, 2147483647, integer=True)
    if not total:
        raise HTTPException(422, "Total marks must be a positive whole number.")
    count = 0 if (questions or "").strip() in ("", "0") else _number(questions, MAX_Q, integer=True)
    if count is None or count > total:
        raise HTTPException(422, f"Enter 1–{min(MAX_Q, total)} questions with a whole-number maximum for each, or leave the count blank.")
    return total, count


@router.post("/exam-pdf/upload")
async def teacher_exam_pdf_upload(subject: str = Form(...), title: str = Form(""),
                                  class_name: str = Form(""), chapter: str = Form(""),
                                  medium: str = Form("English"), batch_ids: str = Form(""),
                                  duration_min: str = Form("60"), scheduled_at: str = Form(""), schedule_mode: str = Form(""),
                                  marks: str = Form("100"), total_questions: str = Form("0"),
                                  tt_connect: str = Form(""), tt_slot_id: str = Form(""), tt_slot_ids: str = Form(""),
                                  q_pdf: UploadFile = File(...), s_pdf: UploadFile = File(...),
                                  db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    """Mission 75 PDF test: Question PDF + Answer(solution) PDF. Ye ek NORMAL subjective test
    banta hai (student ko 'Start Test', question PDF, apni answer-sheet upload, teacher grades).
    Solution PDF student ko time khatam hone par milta hai. Multi-batch."""
    _ensure_exam_columns(db)
    tp = get_teacher_profile(current_user, db)
    if schedule_mode == "boards" and (not _exam_parse_dt(scheduled_at) or not _parse_dur(duration_min)):
        raise HTTPException(422, "Boards requires a scheduled start (IST) and duration.")
    _marks, _qc = _pdf_paper_size(marks, total_questions)
    qd = await q_pdf.read(); sd = await s_pdf.read()
    if not qd or not sd:
        raise HTTPException(status_code=400, detail="Both the Question PDF and the Answer PDF are required.")
    try:
        qd = _compress_pdf(qd); sd = _compress_pdf(sd)
    except Exception:
        pass
    if _SR is not None and subject:
        subject = _SR.canon_display(subject.strip(), class_name)
    R2 = __import__("r2_storage")
    qkey = R2.store_file_value(R2.new_key("exam-pdf", "q.pdf"), qd, "application/pdf")
    skey = R2.store_file_value(R2.new_key("exam-pdf", "s.pdf"), sd, "application/pdf")
    _title = (title.strip() or ("Mission 75 - " + (chapter.strip() or (subject or "").strip())))
    _dur = _parse_dur(duration_min)
    _sched = _exam_parse_dt(scheduled_at) if (scheduled_at or "").strip() else None
    made = []
    copies = {}
    for _tb in _batch_ids_from_str(batch_ids):
        ex = Exam(teacher_id=tp.id, teacher_name=current_user.name, subject=(subject or "").strip(),
                  title=_title, chapter=((chapter or "").strip() or None), test_type="subjective",
                  class_name=(class_name or "").strip(), medium=medium, total_marks=_marks,
                  duration_min=(_dur or 0), scheduled_at=_sched, batch_id=_tb, q_pdf=qkey, s_pdf=skey, q_count=_qc)
        db.add(ex); db.flush()
        _ep.set_mode(db, ex, schedule_mode, new=True)
        db.add(ExamQuestion(exam_id=ex.id, q_no=1, max_marks=_marks,
               question_text="Attempt the full question paper attached above, then upload a clear photo (or PDF) of your complete answer sheet."))
        made.append((ex.id, _tb))
        copies[_tb] = ex
    if (tt_connect or "").strip().lower() in ("1", "true", "yes", "on"):
        selected = tt_slot_ids if isinstance(tt_slot_ids, str) and tt_slot_ids else tt_slot_id
        _set_exam_slots(db, tp, copies, selected)
    db.commit()
    for _eid, _tb in made:
        try:
            _notify_new_content(db, _tb, (subject or "").strip(), current_user.name, "test", exam_id=_eid, gender=tp.gender)
        except Exception:
            pass
    return {"ok": True, "id": (made[0][0] if made else None), "batches": len(made)}


def _staff_uploaded_exam_file(db, exam_id, kind, *, teacher_id):
    if kind not in ("q", "a"):
        raise HTTPException(400, "Choose questions or answers.")
    column = Exam.s_pdf if kind == "a" else Exam.q_pdf
    query = db.query(column).filter(Exam.id == exam_id, Exam.is_active == True)
    if teacher_id is not None:
        query = query.filter(Exam.teacher_id == teacher_id)
    ref = query.scalar()
    if not ref:
        raise HTTPException(status_code=404, detail="No PDF")
    return __import__("r2_storage").proxy_response(ref, "application/pdf",
                        ("answers.pdf" if kind == "a" else "questions.pdf"), False, sniff=True, force_proxy=True)


@router.get("/mission75-pdf/{eid}/file")
def teacher_mission75_pdf_file(eid: int, kind: str = "q", db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    tp = get_teacher_profile(current_user, db)
    return _staff_uploaded_exam_file(db, eid, kind, teacher_id=tp.id)


@router.patch("/exam-pdf/{eid}")
async def teacher_exam_pdf_edit(eid: int, subject: str = Form(""), title: str = Form(""),
                                class_name: str = Form(""), chapter: str = Form(""),
                                medium: str = Form("English"), batch_id: str = Form(""),
                                duration_min: str = Form("60"), scheduled_at: str = Form(""), schedule_mode: str = Form(""),
                                marks: str = Form(""), total_questions: str = Form(""),
                                tt_connect: str = Form(""), tt_slot_id: str = Form(""),
                                q_pdf: Optional[UploadFile] = File(None), s_pdf: Optional[UploadFile] = File(None),
                                db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    """Edit a Mission 75 PDF test — details/marks/total-questions/batch, and optionally replace
    the Question/Answer PDFs (leave a file empty to keep the existing one)."""
    from models import Exam, ExamQuestion
    tp = get_teacher_profile(current_user, db)
    ex = db.query(Exam).filter(Exam.id == eid, Exam.teacher_id == tp.id, Exam.archive_gen_id.is_(None)).with_for_update().first()
    original_batch = ex.batch_id if ex else None
    if not ex:
        raise HTTPException(status_code=404, detail="Not found")
    if (subject or "").strip():
        ex.subject = (_SR.canon_display(subject.strip(), class_name) if _SR is not None else subject.strip())
    if (title or "").strip():
        ex.title = title.strip()
    ex.class_name = (class_name or "").strip()
    ex.chapter = ((chapter or "").strip() or None)
    ex.medium = medium or ex.medium
    ex.duration_min = _parse_dur(duration_min)
    ex.scheduled_at = _exam_parse_dt(scheduled_at) if (scheduled_at or "").strip() else None
    _ep.set_mode(db, ex, schedule_mode)
    total, count = _pdf_paper_size(marks or ex.total_marks, total_questions or str(ex.q_count or 0))
    if total != ex.total_marks or count != ex.q_count:
        # An overall-only legacy grade does not fix the question count. A
        # question-wise result does, even when imported before q_count was set.
        saved = (db.query(ExamResult.q_no).join(ExamAttempt, ExamAttempt.id == ExamResult.attempt_id)
                 .filter(ExamAttempt.exam_id == ex.id).order_by(ExamResult.q_no.desc())
                 .with_for_update().first())
        if saved and (total != ex.total_marks or (saved.q_no > 1 and saved.q_no != count)):
            raise HTTPException(409, "Saved grades use the existing paper. Keep its marks and question count, or create a new test.")
    ex.total_marks, ex.q_count = total, count
    try:
        _b = int(batch_id) if (batch_id not in ("", None, "0")) else 0
        ex.batch_id = (_b or None)
    except Exception:
        pass
    R2 = __import__("r2_storage")
    if q_pdf is not None:
        qd = await q_pdf.read()
        if qd:
            try:
                qd = _compress_pdf(qd)
            except Exception:
                pass
            ex.q_pdf = R2.store_file_value(R2.new_key("exam-pdf", "q.pdf"), qd, "application/pdf")
    if s_pdf is not None:
        sd = await s_pdf.read()
        if sd:
            try:
                sd = _compress_pdf(sd)
            except Exception:
                pass
            ex.s_pdf = R2.store_file_value(R2.new_key("exam-pdf", "s.pdf"), sd, "application/pdf")
    q = db.query(ExamQuestion).filter(ExamQuestion.exam_id == ex.id).order_by(ExamQuestion.q_no).first()
    if q:
        q.max_marks = ex.total_marks
    link = (tt_connect or "").strip().lower()
    if link or original_batch != ex.batch_id:
        ids = tt_slot_id if link in ("1", "true", "yes", "on") else []
        _set_exam_slots(db, tp, {ex.batch_id: ex}, ids, editing=True, previous_batch=original_batch)
    db.commit()
    return {"ok": True, "id": ex.id}


# Values and cell references must survive translation, including case
# (mW vs MW) and the sign of an exponent. Never translate tables or code.
_EXAM_HI_TOKENS = re.compile(
    r"\$[^\n$]+\$|\\[A-Za-z]+|\$?[A-Za-z]{1,3}\$?\d+(?::\$?[A-Za-z]{1,3}\$?\d+)?"
    r"|[A-Za-z]+[₀-₉⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻₊₋]+|\d+(?:[.,]\d+)*(?:[eE][+-]?\d+)?"
    r"|[₹$€£%°+−×÷±≤≥≠≈√∫∑μπΩ²³¹⁰⁴-⁹⁺⁻₀-₉₊₋α-ωΑ-Ω^_=<>*/{}:|]"
    r"|(?<![A-Za-z])(?:[kMcmunpµμGT]?(?:g|kg|s|mol|m|Pa|Hz|K|V|W|J|N|C|A|T|eV|H|F|L|M|Ω)|"
    r"Dr\.?|Cr\.?|INR|Rs\.?|[A-Z]{2,5})(?![A-Za-z])|(?<![A-Za-z])-(?=\s*\d)"
)


def _exam_hi_literal(text):
    if not text or re.search(r"(?m)^\s*(?:[|=]|#include|[a-zA-Z]+\s*\()|\x60|\\begin\{", text):
        return True
    return not re.search(r"[A-Za-z]{2,}", _EXAM_HI_TOKENS.sub(" ", text))


def _exam_hi_translation(src, result):
    if _exam_hi_literal(src):
        return src
    if not isinstance(result, str) or not result.strip():
        return ""
    if _EXAM_HI_TOKENS.findall(src) != _EXAM_HI_TOKENS.findall(result):
        return src
    return _fix_hi_ordinals(result.strip())


def _exam_hi_source(q):
    return (q.q_no, q.question_text or "", q.model_answer or "", tuple(q.options or []))


def _exam_hi_context(ex):
    return (ex.id, ex.subject or "", ex.test_type, ex.medium, ex.title)


def _exam_hi_tasks(qs, context):
    mcq = context[2] == "mcq"
    todo = []
    for q in qs:
        src = _exam_hi_source(q)
        _, text, model, opts = src
        hi = q.options_hi or []
        missing = [i for i, o in enumerate(opts) if mcq and o and
                   (i >= len(hi) or not (hi[i] or "").strip())]
        need_q = text if not (q.question_text_hi or "").strip() else ""
        need_a = model if not mcq and not (q.model_answer_hi or "").strip() else ""
        if need_q or need_a or missing:
            todo.append((q.id, src, need_q, need_a, missing))
    return todo


def _exam_hi_results(todo, subject):
    results = {}
    for qid, src, need_q, need_a, missing in todo:
        _, text, model, opts = src
        use_opts = any(not _exam_hi_literal(opts[i]) for i in missing)
        tr = {}
        if use_opts or not _exam_hi_literal(need_q) or not _exam_hi_literal(need_a):
            try:
                data = grading.translate_question_to_hindi(text, need_a, list(opts) if use_opts else None, subject)
                if isinstance(data, dict):
                    tr = data
            except Exception:
                pass  # The reader falls back to source for missing text.
        values = tr.get("options")
        if not isinstance(values, list) or len(values) != len(opts):
            values = [None] * len(opts)
        choices = {i: _exam_hi_translation(opts[i], values[i]) for i in missing}
        question = _exam_hi_translation(need_q, tr.get("question"))
        answer = _exam_hi_translation(need_a, tr.get("answer"))
        if question or answer or any(choices.values()):
            results[qid] = (src, question, answer, choices)
    return results


def _exam_hi_store(db, context, results):
    # Re-read under short locks after the network call. A teacher can edit
    # or replace a question while translation is running, even reusing its ID.
    if not results:
        return
    exam_id = context[0]
    try:
        current = db.query(Exam.id, Exam.subject, Exam.test_type, Exam.medium, Exam.title).filter(
            Exam.id == exam_id).with_for_update().first()
        if not current or _exam_hi_context(current) != context:
            db.rollback()
            return
        rows = db.query(ExamQuestion).filter(ExamQuestion.exam_id == exam_id).options(
            defer(ExamQuestion.image_b64), defer(ExamQuestion.alt_image_b64),
            defer(ExamQuestion.model_answer_image)).populate_existing().with_for_update().all()
        for q in rows:
            result = results.get(q.id)
            if not result or result[0] != _exam_hi_source(q):
                continue
            _, question, answer, choices = result
            if question and not (q.question_text_hi or "").strip():
                q.question_text_hi = question
            if answer and not (q.model_answer_hi or "").strip():
                q.model_answer_hi = answer
            if choices:
                opts = q.options or []
                hi = list(q.options_hi or []) + [""] * max(0, len(opts) - len(q.options_hi or []))
                fill = [i for i in choices if choices[i] and not (hi[i] or "").strip()]
                if not fill:
                    continue
                for i in fill:
                    hi[i] = choices[i]
                if _bp_duplicate([hi[i] or o for i, o in enumerate(opts)]):
                    for i in fill:  # Revert only generated choices.
                        hi[i] = opts[i]
                q.options_hi = hi
        db.commit()
    except Exception:
        db.rollback()


def _ensure_exam_hindi(db, ex, qs):
    """Prepare a Hindi PDF without occupying a DB connection during translation."""
    if not ex or not qs:
        return
    context = _exam_hi_context(ex)
    todo = _exam_hi_tasks(qs, context)
    if not todo or db.new or db.dirty or db.deleted:
        return
    db.rollback()  # end the read-only PDF lookup
    results = _exam_hi_results(todo, context[1])
    _exam_hi_store(db, context, results)
    qs[:] = db.query(ExamQuestion).filter(ExamQuestion.exam_id == context[0]).order_by(ExamQuestion.q_no).all()


import threading as _threading
_AI_BG_SEM = _threading.Semaphore(2)


def _bg_translate_exam(exam_id):
    """Fill missing Hindi fields in the background, leaving teacher text intact."""
    from database import SessionLocal
    db = SessionLocal()
    try:
        ex = db.query(Exam.id, Exam.subject, Exam.test_type, Exam.medium, Exam.title).filter(Exam.id == exam_id).first()
        if not ex:
            return
        context = _exam_hi_context(ex)
        qs = db.query(ExamQuestion).filter(ExamQuestion.exam_id == exam_id).options(
            defer(ExamQuestion.image_b64), defer(ExamQuestion.alt_image_b64),
            defer(ExamQuestion.model_answer_image)).order_by(ExamQuestion.q_no).all()
        todo = _exam_hi_tasks(qs, context)
    except Exception:
        return
    finally:
        db.close()
    if not todo:
        return
    with _AI_BG_SEM:
        results = _exam_hi_results(todo, context[1])
    if results:
        db = SessionLocal()
        try:
            _exam_hi_store(db, context, results)
        finally:
            db.close()



def _staff_exam_print(db, exam_id, kind, *, teacher_id):
    """Paper only. Never join submissions, student profiles or answer sheets."""
    if kind not in ("q", "s"):
        raise HTTPException(400, "Choose questions or solutions.")
    _ensure_exam_columns(db)
    query = db.query(
        Exam.id, Exam.title, Exam.class_name, Exam.teacher_id, Exam.teacher_name, Exam.subject,
        Exam.chapter, Exam.total_marks, Exam.medium, Exam.duration_min, Exam.test_type,
        Exam.batch_id, Exam.scheduled_at, Exam.q_count, (Exam.q_pdf != "").label("has_qpdf"),
        (Exam.s_pdf != "").label("has_apdf")
    ).filter(Exam.id == exam_id, Exam.is_active == True)
    if teacher_id is not None:
        query = query.filter(Exam.teacher_id == teacher_id)
    ex = query.first()
    if not ex:
        raise HTTPException(404, "Exam not found")
    meta = dict(ex._mapping)
    meta.update(is_pdf=bool(ex.has_qpdf), has_qpdf=bool(ex.has_qpdf), has_apdf=bool(ex.has_apdf),
                schedule_mode=_ep.policy(db, ex))
    questions = []
    if not ex.has_qpdf:
        fields = [ExamQuestion.q_no, ExamQuestion.question_text, ExamQuestion.question_text_hi,
                  ExamQuestion.image_b64, ExamQuestion.alt_image_b64, ExamQuestion.options,
                  ExamQuestion.options_hi, ExamQuestion.max_marks]
        if kind == "s":
            fields.extend([ExamQuestion.model_answer, ExamQuestion.model_answer_hi,
                           ExamQuestion.model_answer_image, ExamQuestion.correct_option,
                           ExamQuestion.explanation, ExamQuestion.explanation_hi])
        rows = db.query(*fields).filter(ExamQuestion.exam_id == ex.id).order_by(ExamQuestion.q_no, ExamQuestion.id)
        questions = [dict(row._mapping) for row in rows]
    return {"exam": meta, "questions": questions}


@router.get("/exam/{exam_id}/print")
def teacher_exam_print(exam_id: int, kind: str = "q", db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    tp = get_teacher_profile(current_user, db)
    return _staff_exam_print(db, exam_id, kind, teacher_id=tp.id)


@router.get("/exam/{exam_id}/pdf")
def teacher_exam_pdf(exam_id: int, medium: str = "english",
                     db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    """Download the full question+answer paper as a PDF in English or Hindi medium."""
    _ensure_exam_columns(db)
    import exam_pdf
    from fastapi import Response
    tp = get_teacher_profile(current_user, db)
    match = (db.query(Exam, Exam.q_pdf != "").options(defer(Exam.q_pdf), defer(Exam.s_pdf))
             .filter(Exam.id == exam_id, Exam.teacher_id == tp.id).first())
    if not match:
        raise HTTPException(404, "Test not found")
    ex, uploaded = match
    if uploaded:
        return _staff_uploaded_exam_file(db, exam_id, "q", teacher_id=tp.id)
    qs = db.query(ExamQuestion).filter(ExamQuestion.exam_id == ex.id).order_by(ExamQuestion.q_no).all()
    med = ("both" if str(medium).lower().startswith("bo") else ("hindi" if str(medium).lower().startswith("hi") else "english"))
    if med in ("hindi", "both"):
        try: _ensure_exam_hindi(db, ex, qs)
        except Exception: pass
    try:
        data = exam_pdf.build_exam_pdf(ex, qs, med)
    except Exception as e:
        raise HTTPException(500, "Could not generate the PDF. The server needs fpdf2, "
                                 "uharfbuzz and the Devanagari font. (%s)" % e)
    safe = _dpp_download_name(ex.title or "test").strip()[:60] or "test"
    return Response(content=data, media_type="application/pdf",
                    headers={"Content-Disposition": 'attachment; filename="%s-%s.pdf"' % (safe, med)})

@router.get("/exams")
def list_exams(db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    _ensure_exam_columns(db)
    from models import ExamView, StudentProfile
    tp = _teacher_report_profile(db, current_user)
    rows = (db.query(Exam, func.length(Exam.q_pdf))
            .options(defer(Exam.q_pdf), defer(Exam.s_pdf), defer(Exam.public_field_config))
            .filter(Exam.teacher_id == tp.id, Exam.is_active == True)
            .order_by(Exam.created_at.desc(), Exam.id.desc()).all())
    ids = [e.id for e, _ in rows]
    boards = _ep.board_ids(db, ids)
    views, downloads = {}, {}
    subs_map = {}   # exam_id -> [{id, name, g}]  (submissions summary for teacher NEW-blink tracking)
    nq_map = {}
    if ids:
        from models import User as _User
        for v in (db.query(ExamView.exam_id, ExamView.student_id, ExamView.action)
                  .filter(ExamView.exam_id.in_(ids)).distinct()):
            (downloads if v.action == "download" else views).setdefault(v.exam_id, set()).add(v.student_id)
        atts = (db.query(ExamAttempt.id, ExamAttempt.exam_id, ExamAttempt.student_id, ExamAttempt.status, ExamAttempt.submitted_at)
                .filter(ExamAttempt.exam_id.in_(ids)).order_by(ExamAttempt.id).all())
        _sids = {a.student_id for a in atts}
        name_map = {}
        if _sids:
            for _sid, _nm in (db.query(StudentProfile.id, _User.name)
                              .join(_User, _User.id == StudentProfile.user_id)
                              .filter(StudentProfile.id.in_(list(_sids))).all()):
                name_map[_sid] = (_nm or ("Student #%d" % _sid))
        for a in atts:
            # a student who attempted the test has obviously seen it -> viewer too
            views.setdefault(a.exam_id, set()).add(a.student_id)
            subs_map.setdefault(a.exam_id, []).append({
                "id": a.id, "name": name_map.get(a.student_id, "Student"),
                "submitted_at": a.submitted_at.isoformat() if a.submitted_at else "",
                "g": (a.status == "graded")})
        # question counts in one grouped query (no per-exam N+1)
        from sqlalchemy import func as _f
        for _eid, _c in (db.query(ExamQuestion.exam_id, _f.count(ExamQuestion.id))
                         .filter(ExamQuestion.exam_id.in_(ids)).group_by(ExamQuestion.exam_id).all()):
            nq_map[_eid] = _c
    out = []
    for e, pdf_size in rows:
        _sl = subs_map.get(e.id, [])
        _is_pdf = bool(pdf_size)
        _qc = int(getattr(e, "q_count", 0) or 0)
        # PDF / Mission 75 tests store the WHOLE paper as one gradeable placeholder row (manual
        # grading), so counting ExamQuestion rows shows "1". The real question count the teacher
        # entered lives in q_count -> report that for PDF tests.
        nq = _qc if (_is_pdf and _qc > 0) else nq_map.get(e.id, 0)
        na = len(_sl)
        ng = sum(1 for s in _sl if s["g"])
        out.append({"subs": _sl,
                    "id": e.id, "title": e.title, "subject": e.subject, "chapter": e.chapter,
                    "class_name": getattr(e, "class_name", "") or "",
                    "group_key": f"{e.teacher_id}:{e.archive_gen_id}:{e.test_type}:{e.total_marks}:" + _exam_sig(e) + _ep.group(e, e.id in boards),
                    "schedule_mode": "boards" if e.id in boards else "competitive",
                    "test_type": e.test_type, "total_marks": e.total_marks, "duration_min": e.duration_min or (60 if e.scheduled_at else 0),
                    "is_pdf": _is_pdf,
                    "medium": e.medium, "questions": nq, "q_count": _qc, "attempts": na, "graded": ng,
                    "views": len(views.get(e.id, ())), "downloads": len(downloads.get(e.id, ())),
                    "viewer_ids": sorted(views.get(e.id, ())), "downloader_ids": sorted(downloads.get(e.id, ())),
                    "scheduled_at": e.scheduled_at.isoformat() if getattr(e, "scheduled_at", None) else None,
                    "batch_id": getattr(e, "batch_id", None),
                    "public_enabled": bool(getattr(e, "public_enabled", False)),
                    "public_token": (getattr(e, "public_token", "") or ""),
                    "created_at": e.created_at.isoformat() if e.created_at else None})
    return out


@router.post("/exam/{eid}/copy")
def copy_exam_to_batch(eid: int, payload: dict = Body(...), background_tasks: BackgroundTasks = None, db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    """Ek existing test ko EK YA ZYADA batch ke liye COPY karo — poore questions same, bas naya batch +
    nayi date (aur chaaho to naya title). Original bilkul chhua nahi jaata. Multi-batch: Data Entry
    jaisa subject jo saare batches me hota hai, ek hi baar me sabhi ko diya ja sakta hai. Har target
    batch ke students ko notification bhi jaata hai."""
    _ensure_exam_columns(db)
    tp = get_teacher_profile(current_user, db)
    src = db.query(Exam).filter(Exam.id == eid, Exam.teacher_id == tp.id, Exam.is_active == True).first()
    if not src:
        raise HTTPException(404, "Test not found")
    targets = _copy_target_batches(payload)
    if not targets:
        raise HTTPException(400, "Select at least one target batch")
    _sched = _exam_parse_dt(payload.get("scheduled_at"))
    _title = ((payload.get("title") or "").strip() or src.title)
    _chapter = (payload.get("chapter") if payload.get("chapter") is not None else src.chapter)
    # fresh=True  -> ye copy(ies) ek NAYA copy_group paate hain -> alag card, apne attempts (purane
    #                batch ke attempts/comparison se bilkul alag). Saare chune batch ek hi naye card me.
    # fresh=False -> source ka copy_group inherit (ya None) -> purane card me hi merge (current behavior).
    _mode = payload.get("schedule_mode") or _ep.policy(db, src)
    # Legacy chapter strings include a hidden start marker in their card
    # identity. Keep it only for a scheduled copy and never clone a stale time.
    import re
    marker = re.search(r"⟦S:([^⟧]+)⟧", src.chapter or "")
    _chapter = re.sub(r"⟦S:[^⟧]+⟧", "", _chapter or "").strip()
    if marker and _sched:
        stamp = marker.group(1) if _exam_parse_dt(marker.group(1)) == _sched else _sched.isoformat(timespec="minutes")
        _chapter = (_chapter + " ⟦S:" + stamp + "⟧").strip()
    _fresh = bool((payload or {}).get("fresh"))
    if _fresh:
        import uuid as _uuid
        _cg = "cp" + _uuid.uuid4().hex[:18]
    else:
        _cg = getattr(src, "copy_group", None)
    qsrc = db.query(ExamQuestion).filter(ExamQuestion.exam_id == eid).order_by(ExamQuestion.q_no.asc(), ExamQuestion.id.asc()).all()
    made = []
    for tb in targets:
        new_ex = Exam(
            teacher_id=tp.id, teacher_name=src.teacher_name,
            subject=src.subject, title=_title, chapter=_chapter,
            test_type=src.test_type, class_name=(src.class_name or ""), medium=src.medium,
            total_marks=src.total_marks, duration_min=src.duration_min or 0,
            q_pdf=src.q_pdf, s_pdf=src.s_pdf, q_count=src.q_count, ranking_mode=src.ranking_mode,
            scheduled_at=_sched, is_active=True, batch_id=tb, copy_group=_cg)
        db.add(new_ex); db.flush()
        _ep.set_mode(db, new_ex, _mode, new=True)
        for q in qsrc:
            db.add(ExamQuestion(
                exam_id=new_ex.id, q_no=q.q_no, question_text=q.question_text, max_marks=q.max_marks,
                model_answer=q.model_answer, options=q.options, correct_option=q.correct_option,
                image_b64=q.image_b64, question_text_hi=q.question_text_hi, model_answer_hi=q.model_answer_hi,
                options_hi=q.options_hi, model_answer_image=q.model_answer_image, alt_image_b64=q.alt_image_b64,
                explanation=q.explanation, explanation_hi=q.explanation_hi))
        made.append(new_ex.id)
    db.commit()
    _cls_src = getattr(src, "class_name", "")
    _tname = current_user.name
    _gender = tp.gender
    for idx, tb in enumerate(targets):
        _eid = made[idx] if idx < len(made) else None
        if background_tasks is not None and _eid:
            try:
                background_tasks.add_task(_bg_notify_new_content, _eid, tb, src.subject, _tname, "test", _cls_src, _gender)
                continue
            except Exception:
                pass
        try:
            _notify_new_content(db, tb, src.subject, _tname, "test", class_name=_cls_src, gender=_gender)
        except Exception:
            pass
    return {"ok": True, "ids": made, "count": len(made), "batches": len(targets)}



    _ensure_exam_columns(db)
    from models import ExamView, StudentProfile
    tp = get_teacher_profile(current_user, db)
    ex = db.query(Exam).filter(Exam.id == exam_id, Exam.teacher_id == tp.id).first()
    if not ex:
        raise HTTPException(404, "Test not found")
    rows = db.query(ExamView).filter(ExamView.exam_id == exam_id).all()
    attempts = db.query(ExamAttempt).filter(ExamAttempt.exam_id == exam_id).all()
    sids = list({r.student_id for r in rows} | {a.student_id for a in attempts})
    smap = {}
    if sids:
        for sp in db.query(StudentProfile).filter(StudentProfile.id.in_(sids)).all():
            smap[sp.id] = (sp.user.name if sp.user else ("Student #%d" % sp.id))
    viewers, downloaders, seen = [], [], set()
    for r in rows:
        entry = {"student_id": r.student_id, "name": smap.get(r.student_id, "Student"),
                 "at": str(r.created_at)[:16]}
        if r.action == "download":
            downloaders.append(entry)
        else:
            seen.add(r.student_id)
            viewers.append(entry)
    # attempted => viewed (covers tests taken before view-tracking existed)
    for a in attempts:
        if a.student_id in seen:
            continue
        seen.add(a.student_id)
        viewers.append({"student_id": a.student_id, "name": smap.get(a.student_id, "Student"),
                        "at": str(a.submitted_at)[:16] if getattr(a, "submitted_at", None) else ""})
    return {"material": {"id": ex.id, "title": ex.title, "type": "test",
                         "subject": ex.subject, "chapter": ex.chapter, "part": None},
            "viewers": viewers, "downloaders": downloaders}

@router.post("/exam/{exam_id}/reset-attempts")
def exam_reset_attempts(exam_id: int, payload: dict = Body(default={}),
                        db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    """Is test ke attempts clear karo taaki students dobara de sakein. `only_broken=True`
    ho to sirf wo MCQ attempts hatao jinke answers empty the (purane bug ke shikaar)."""
    _ensure_exam_columns(db)
    tp = get_teacher_profile(current_user, db)
    _see = _teacher_sees_students(tp, db)
    ex = db.query(Exam).filter(Exam.id == exam_id, Exam.teacher_id == tp.id).first()
    if not ex:
        raise HTTPException(404, "Exam not found")
    only_broken = bool((payload or {}).get("only_broken"))
    atts = db.query(ExamAttempt).filter(ExamAttempt.exam_id == exam_id).all()
    from models import ExamSession
    if only_broken and ex.test_type != "mcq":
        raise HTTPException(400, "Empty attempt recovery is for MCQs only.")
    removed = 0
    for a in atts:
        if only_broken:
            ma = a.mcq_answers or {}
            has_ans = any(v not in (None, "", []) for v in ma.values())
            if has_ans:
                continue
        db.query(ExamSession).filter_by(exam_id=exam_id, student_id=a.student_id).delete(synchronize_session=False)
        db.query(_ep.SubmissionTiming).filter_by(attempt_id=a.id).delete(synchronize_session=False)
        db.query(ExamResult).filter(ExamResult.attempt_id == a.id).delete(synchronize_session=False)
        db.delete(a)
        removed += 1
    db.commit()
    return {"ok": True, "removed": removed}


@router.get("/exam-group/attempts")
def exam_group_attempts(ids: str = "", batch: int = 0,
                        db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    """Aggregated attempts across all batch-copies of one test, each tagged with its exam_id + batch.
    Grading still works per attempt (attempt carries its own exam_id). Optional ?batch= narrows."""
    from models import StudentProfile
    _ensure_exam_columns(db)
    tp = get_teacher_profile(current_user, db)
    _see = _teacher_sees_students(tp, db)
    exams = _exam_group_exams(db, tp, ids)
    if not exams:
        raise HTTPException(404, "Test not found")
    bmeta, bmap = _exam_batch_meta(db, exams)
    exam_batch = {e.id: getattr(e, "batch_id", None) for e in exams}
    sel_label = _blabel_from(batch, bmap) if batch else None
    use_ids = [e.id for e in exams if (not sel_label or _blabel_from(getattr(e, "batch_id", None), bmap) == sel_label)]
    atts = (db.query(ExamAttempt).filter(ExamAttempt.exam_id.in_(use_ids))
            .order_by(ExamAttempt.submitted_at.desc()).all())
    out = []
    late = _ep.late_map(db, [a.id for a in atts])
    for a in atts:
        _atl = getattr(a, "attempted", None)
        _skl = getattr(a, "skipped", None)
        _sp = db.query(StudentProfile).filter(StudentProfile.id == a.student_id).first()
        _su = _sp.user if _sp else None
        bid = exam_batch.get(a.exam_id)
        bn, se = bmap.get(bid, ("", ""))
        blab = bn if not se or (se.lower() in (bn or "").lower()) else (bn + " — " + se)
        out.append({"attempt_id": a.id, "late_seconds": late.get(a.id, 0), "exam_id": a.exam_id, "student_id": a.student_id,
            "student_name": a.student_name, "batch_label": (blab or "All students"),
            "status": a.status, "total_awarded": a.total_awarded, "verdict": a.verdict,
            "has_answer": bool(a.answer_image_b64),
            "reupload_allowed": bool(getattr(a, "reupload_allowed", False)),
            "reupload_remark": (getattr(a, "reupload_remark", None) or ""),
            "feedback": a.overall_feedback, "mcq_answers": (a.mcq_answers or {}),
            "results": [{"q_no": rr.q_no, "marks": rr.marks_awarded,
                         "max": rr.max_marks, "remark": rr.remark or ""}
                        for rr in db.query(ExamResult).filter(ExamResult.attempt_id == a.id)
                                    .order_by(ExamResult.q_no).all()],
            "phone": ((_sp.phone if _sp else None) if _see else None),
            "student_code": (_su.user_id if _su else None),
            "batch": (_sp.batch_name if _sp else None),
            "class_level": (_sp.class_level if _sp else None),
            "medium": (_sp.medium if _sp else None), "email": (_sp.email if _sp else None),
            "subjects": ((_sp.subjects or []) if _sp else []),
            "attempted_count": (len(_atl) if isinstance(_atl, list) else None),
            "skipped_count": (len(_skl) if isinstance(_skl, list) else None),
            "submitted_at": a.submitted_at.isoformat() if a.submitted_at else None})
    rep = exams[0]
    qrows = db.query(ExamQuestion).filter(ExamQuestion.exam_id == rep.id).order_by(ExamQuestion.q_no).all()
    questions = [{"q_no": q.q_no, "question_text": q.question_text, "max_marks": q.max_marks,
                  "model_answer": q.model_answer, "options": q.options,
                  "correct_option": q.correct_option, "image_b64": q.image_b64,
                  "question_text_hi": q.question_text_hi, "model_answer_hi": q.model_answer_hi,
                  "options_hi": q.options_hi, "model_answer_image": q.model_answer_image,
                  "alt_image_b64": getattr(q, "alt_image_b64", None),
                  "explanation": q.explanation, "explanation_hi": q.explanation_hi} for q in qrows]
    return {"exam": {"schedule_mode": _ep.policy(db, rep), "id": rep.id, "title": rep.title, "total_marks": rep.total_marks,
                     "test_type": rep.test_type, "subject": rep.subject, "chapter": rep.chapter,
                     "medium": rep.medium, "duration_min": rep.duration_min,
                     "class_name": getattr(rep, "class_name", "") or "",
                     "is_pdf": bool(getattr(rep, "q_pdf", None)),
                     "q_count": int(getattr(rep, "q_count", 0) or 0)},
            "batches": bmeta, "questions": questions, "attempts": out}


@router.get("/exam/{exam_id}/attempts")
def exam_attempts(exam_id: int, db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    from models import StudentProfile
    _ensure_exam_columns(db)
    tp = get_teacher_profile(current_user, db)
    _see = _teacher_sees_students(tp, db)
    ex = db.query(Exam).filter(Exam.id == exam_id, Exam.teacher_id == tp.id).first()
    if not ex:
        raise HTTPException(404, "Exam not found")
    atts = db.query(ExamAttempt).filter(ExamAttempt.exam_id == exam_id).order_by(ExamAttempt.submitted_at.desc()).all()
    out = []
    late = _ep.late_map(db, [a.id for a in atts])
    for a in atts:
        _atl = getattr(a, "attempted", None)
        _skl = getattr(a, "skipped", None)
        _sp = db.query(StudentProfile).filter(StudentProfile.id == a.student_id).first()
        _su = _sp.user if _sp else None
        out.append({"attempt_id": a.id, "late_seconds": late.get(a.id, 0), "student_id": a.student_id, "student_name": a.student_name,
            "status": a.status, "total_awarded": a.total_awarded, "verdict": a.verdict,
            "has_answer": bool(a.answer_image_b64),
            "reupload_allowed": bool(getattr(a, "reupload_allowed", False)),
            "reupload_remark": (getattr(a, "reupload_remark", None) or ""),
            "feedback": a.overall_feedback,
            # student ne MCQ me konsa option choose kiya (q_no -> selected option text) — taaki
            # teacher/student ko Google-Form jaisa answer-review dikhaya ja sake.
            "mcq_answers": (a.mcq_answers or {}),
            "results": [{"q_no": rr.q_no, "marks": rr.marks_awarded,
                         "max": rr.max_marks, "remark": rr.remark or ""}
                        for rr in db.query(ExamResult)
                                    .filter(ExamResult.attempt_id == a.id)
                                    .order_by(ExamResult.q_no).all()],
            "phone": ((_sp.phone if _sp else None) if _see else None),
            "student_code": (_su.user_id if _su else None),
            "batch": (_sp.batch_name if _sp else None),
            "class_level": (_sp.class_level if _sp else None),
            "medium": (_sp.medium if _sp else None),
            "email": (_sp.email if _sp else None),
            "subjects": ((_sp.subjects or []) if _sp else []),
            "attempted_count": (len(_atl) if isinstance(_atl, list) else None),
            "skipped_count": (len(_skl) if isinstance(_skl, list) else None),
            "submitted_at": a.submitted_at.isoformat() if a.submitted_at else None})
    qrows = db.query(ExamQuestion).filter(ExamQuestion.exam_id == exam_id).order_by(ExamQuestion.q_no).all()
    questions = [{"q_no": q.q_no, "question_text": q.question_text, "max_marks": q.max_marks,
                  "model_answer": q.model_answer, "options": q.options,
                  "correct_option": q.correct_option, "image_b64": q.image_b64,
                  "question_text_hi": q.question_text_hi, "model_answer_hi": q.model_answer_hi,
                  "options_hi": q.options_hi, "model_answer_image": q.model_answer_image,
                  "alt_image_b64": getattr(q, "alt_image_b64", None),
                  "explanation": q.explanation, "explanation_hi": q.explanation_hi} for q in qrows]
    return {"exam": {"schedule_mode": _ep.policy(db, ex), "id": ex.id, "title": ex.title, "total_marks": ex.total_marks,
                     "test_type": ex.test_type, "subject": ex.subject, "chapter": ex.chapter,
                     "medium": ex.medium, "duration_min": ex.duration_min,
                     "class_name": getattr(ex, "class_name", "") or "",
                     "batch_id": getattr(ex, "batch_id", None),
                     "is_pdf": bool(getattr(ex, "q_pdf", None)),
                     "q_count": int(getattr(ex, "q_count", 0) or 0),
                     "scheduled_at": ex.scheduled_at.isoformat() if getattr(ex, "scheduled_at", None) else None},
            "questions": questions, "attempts": out}


# ===================== PUBLIC SHAREABLE MCQ TEST (Google-Form style) =====================
@router.post("/exam/{exam_id}/public-share")
def exam_public_share(exam_id: int, payload: dict = Body(...), db: Session = Depends(get_db),
                      current_user=Depends(get_teacher)):
    """Turn the public link ON/OFF for an MCQ test + choose which guest fields to collect."""
    import secrets
    tp = get_teacher_profile(current_user, db)
    ex = db.query(Exam).filter(Exam.id == exam_id, Exam.teacher_id == tp.id).first()
    if not ex:
        raise HTTPException(404, "Exam not found")
    if (ex.test_type or "") != "mcq":
        raise HTTPException(400, "Only objective (MCQ) tests can be shared via a public link.")
    import json as _json
    import public_routes as _pr
    enabled = bool(payload.get("enabled"))
    # NEW: rich field config (Google-Form style) — dropdown (class) + custom fields.
    # Falls back to the legacy simple `fields` list for older clients.
    cfg = payload.get("field_config")
    if isinstance(cfg, list):
        clean, known_order = [], []
        for f in cfg:
            if not isinstance(f, dict):
                continue
            k = str(f.get("key") or "").strip()[:40]
            if not k:
                continue
            lbl = (str(f.get("label") or "").strip()
                   or _pr.PUBLIC_FIELD_LABELS.get(k, k))[:60]
            typ = "select" if (f.get("type") in ("select", "dropdown")) else "text"
            opts = ([str(o).strip()[:60] for o in (f.get("options") or []) if str(o).strip()][:20]
                    if typ == "select" else [])
            req = bool(f.get("required", True))
            clean.append({"key": k, "label": lbl, "type": typ, "options": opts, "required": req})
            if k in _pr.PUBLIC_FIELD_LABELS:
                known_order.append(k)
        ex.public_field_config = _json.dumps({"fields": clean})
        ex.public_fields = ",".join(known_order)
    else:
        allow = {"email", "class", "city", "nios_ref"}
        fields = [f for f in (payload.get("fields") or []) if f in allow]
        ex.public_fields = ",".join(fields)
        ex.public_field_config = ""   # clear -> fallback to CSV
    ex.public_enabled = enabled
    if enabled and not (ex.public_token or "").strip():
        ex.public_token = secrets.token_urlsafe(9)   # ~12-char unguessable slug
    # ---- Competitive scoring (Phase 1): NORMAL (har question apne max_marks) ya
    #      COMPETITIVE (+4/-1/0 JEE-style). Default/galat input -> NORMAL, koi change nahi. ----
    sc = payload.get("scoring")
    if isinstance(sc, dict):
        mode = str(sc.get("mode") or "NORMAL").strip().upper()
        if mode != "COMPETITIVE":
            mode = "NORMAL"
        ex.exam_mode = mode
        if mode == "COMPETITIVE":
            def _num(v, d):
                try:
                    return float(v)
                except Exception:
                    return d
            mc = _num(sc.get("correct"), 4.0)
            if mc <= 0:            # correct marks hamesha > 0 warna "out of" toot jaata
                mc = 4.0
            ex.mark_correct = mc
            ex.mark_wrong = _num(sc.get("wrong"), -1.0)       # negative allowed (penalty)
            ex.mark_unanswered = _num(sc.get("unanswered"), 0.0)
    # ---- Integrity / Secure mode (Phase 3) ----
    ig = payload.get("integrity")
    if isinstance(ig, dict):
        m = str(ig.get("mode") or "OFF").strip().upper()
        if m not in ("OFF", "STANDARD", "STRICT"):
            m = "OFF"
        ex.integrity_mode = m
        try:
            mv = int(ig.get("max_violations"))
        except Exception:
            mv = 3
        ex.max_violations = min(20, max(1, mv))
    # ---- Randomization (Phase 4) ----
    rnd = payload.get("randomize")
    if isinstance(rnd, dict):
        ex.randomize_questions = bool(rnd.get("questions"))
        ex.randomize_options = bool(rnd.get("options"))
    # ---- Ranking visibility (Phase 5): auto | manual | off, + manual declare ----
    rkp = payload.get("ranking")
    if isinstance(rkp, dict):
        rm = str(rkp.get("mode") or "auto").strip().lower()
        if rm not in ("auto", "manual", "off"):
            rm = "auto"
        ex.ranking_mode = rm
        if rm == "manual":
            if "declared" in rkp:
                ex.ranking_declared = bool(rkp.get("declared"))
        else:
            ex.ranking_declared = False       # auto/off me declare flag ka matlab nahi
    db.commit()
    return {"ok": True, "enabled": bool(ex.public_enabled), "token": (ex.public_token or ""),
            "link": (("/t/" + ex.public_token) if ex.public_token else ""),
            "field_config": _pr.public_fields_cfg(ex),
            "scoring": {"mode": (ex.exam_mode or "NORMAL"),
                        "correct": float(ex.mark_correct or 0),
                        "wrong": float(ex.mark_wrong or 0),
                        "unanswered": float(ex.mark_unanswered or 0)},
            "integrity": {"mode": (getattr(ex, "integrity_mode", None) or "OFF"),
                          "max_violations": int(getattr(ex, "max_violations", 3) or 3)},
            "randomize": {"questions": bool(getattr(ex, "randomize_questions", False)),
                          "options": bool(getattr(ex, "randomize_options", False))},
            "ranking": {"mode": (getattr(ex, "ranking_mode", None) or "auto"),
                        "declared": bool(getattr(ex, "ranking_declared", False))}}


@router.get("/exam/{exam_id}/public-responses")
def exam_public_responses(exam_id: int, db: Session = Depends(get_db),
                          current_user=Depends(get_teacher)):
    """TEACHER view — privacy: ONLY name + score. Phone / email / city / NIOS ref and every
    custom detail are NEVER returned here; those live only in the admin tracker."""
    from models import PublicExamAttempt
    import public_routes as _pr
    tp = get_teacher_profile(current_user, db)
    ex = db.query(Exam).filter(Exam.id == exam_id, Exam.teacher_id == tp.id).first()
    if not ex:
        raise HTTPException(404, "Exam not found")
    rows = (db.query(PublicExamAttempt).filter(PublicExamAttempt.exam_id == exam_id)
            .order_by(PublicExamAttempt.created_at.desc()).all())  # time-desc: table + NEW badge
    # INTEGRITY-AWARE ranking (honest students above rule-breakers) — top 10 + per-row rank
    ranked = sorted(rows, key=lambda r: _pr._integrity_rank_key(
        r.total_awarded, getattr(r, "violations", 0), r.created_at, r.id))
    rank_of = {r.id: i + 1 for i, r in enumerate(ranked)}
    leaderboard = [{"rank": i + 1, "name": (r.name or "Student"),
                    "score": r.total_awarded, "total": r.total_marks,
                    "correct": r.correct_count,
                    "violations": int(getattr(r, "violations", 0) or 0)}
                   for i, r in enumerate(ranked[:10])]
    return {"enabled": bool(ex.public_enabled), "token": (ex.public_token or ""),
            "title": ex.title or "", "subject": ex.subject or "",
            "teacher_name": ex.teacher_name or "",
            "leaderboard": leaderboard,
            "link": (("/t/" + ex.public_token) if ex.public_token else ""),
            "field_config": _pr.public_fields_cfg(ex),
            "views": int(getattr(ex, "public_views", 0) or 0),
            "scoring": {"mode": (getattr(ex, "exam_mode", None) or "NORMAL"),
                        "correct": float(getattr(ex, "mark_correct", 1.0) or 0),
                        "wrong": float(getattr(ex, "mark_wrong", 0.0) or 0),
                        "unanswered": float(getattr(ex, "mark_unanswered", 0.0) or 0)},
            "integrity": {"mode": (getattr(ex, "integrity_mode", None) or "OFF"),
                          "max_violations": int(getattr(ex, "max_violations", 3) or 3)},
            "randomize": {"questions": bool(getattr(ex, "randomize_questions", False)),
                          "options": bool(getattr(ex, "randomize_options", False))},
            "ranking": {"mode": (getattr(ex, "ranking_mode", None) or "auto"),
                        "declared": bool(getattr(ex, "ranking_declared", False))},
            "scheduled": bool(getattr(ex, "scheduled_at", None)),
            "total_marks": (ex.total_marks or 0), "count": len(rows),
            # name + score ONLY — no personal details for the teacher
            "responses": [{"id": r.id, "name": r.name, "rank": rank_of.get(r.id),
                           "score": r.total_awarded, "total": r.total_marks,
                           "correct": r.correct_count, "q_total": r.q_total,
                           "violations": int(getattr(r, "violations", 0) or 0),
                           "flagged": bool(getattr(r, "flagged", False)),
                           "at": (r.created_at.isoformat() if r.created_at else None)} for r in rows]}


@router.get("/exam/{exam_id}/public-export")
def exam_public_export(exam_id: int, db: Session = Depends(get_db),
                       current_user=Depends(get_teacher)):
    """TEACHER export — name + score only (personal details are admin-only)."""
    import csv as _csv, io as _io, re as _re2
    from fastapi.responses import Response as _Resp
    from models import PublicExamAttempt
    tp = get_teacher_profile(current_user, db)
    ex = db.query(Exam).filter(Exam.id == exam_id, Exam.teacher_id == tp.id).first()
    if not ex:
        raise HTTPException(404, "Exam not found")
    rows = (db.query(PublicExamAttempt).filter(PublicExamAttempt.exam_id == exam_id)
            .order_by(PublicExamAttempt.created_at.desc()).all())
    buf = _io.StringIO()
    buf.write("﻿")   # BOM -> Excel me Hindi/UTF-8 sahi khule
    w = _csv.writer(buf)
    w.writerow(["Name", "Score", "Out of", "Correct", "Questions", "Submitted At"])
    for r in rows:
        w.writerow([r.name or "", r.total_awarded, r.total_marks,
                    r.correct_count, r.q_total,
                    (r.created_at.strftime("%Y-%m-%d %H:%M") if r.created_at else "")])
    fn = "scores-%s.csv" % ((_re2.sub(r"[^A-Za-z0-9]+", "-", (ex.title or "test")).strip("-")[:40]) or "test")
    return _Resp(content=buf.getvalue(), media_type="text/csv; charset=utf-8",
                 headers={"Content-Disposition": 'attachment; filename="%s"' % fn})


def _exam_verdict_t(aw, tot):
    if not tot:
        return "Good"
    p = aw / tot * 100
    return "Excellent" if p >= 80 else ("Good" if p >= 50 else "Needs Improvement")

def _notify_exam_result_t(db, att, ex):
    """Notify the student that their test result is ready."""
    try:
        from models import StudentProfile
        sp = db.query(StudentProfile).filter(StudentProfile.id == att.student_id).first()
        if sp and sp.user_id:
            try:
                sc = "%g" % float(att.total_awarded)
            except Exception:
                sc = str(att.total_awarded)
            db.add(Notification(
                user_id=sp.user_id,
                title=("Result ready: %s" % (ex.title or "Test"))[:200],
                message="Your test has been checked. You scored %s/%s. Tap to view your result and download your answer sheet." % (sc, ex.total_marks),
                notif_type="exam_result"))
    except Exception:
        pass


@router.post("/attempt/{attempt_id}/grade")
def grade_attempt_now(attempt_id: int, db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    _ensure_exam_columns(db)
    tp = get_teacher_profile(current_user, db)
    att = db.query(ExamAttempt).filter(ExamAttempt.id == attempt_id).first()
    if not att:
        raise HTTPException(404, "Attempt not found")
    ex = db.query(Exam).filter(Exam.id == att.exam_id, Exam.teacher_id == tp.id).first()
    if not ex:
        raise HTTPException(403, "Not your test")
    if att.status == "graded":
        return {"status": "graded", "message": "Already graded"}
    if ex.q_pdf and ex.test_type == "subjective":
        raise HTTPException(409, "Use Grade Manually or Import Excel to mark the questions on a PDF paper.")
    qs = db.query(ExamQuestion).filter(ExamQuestion.exam_id == ex.id).order_by(ExamQuestion.q_no).all()
    teacher = ex.teacher_name or "your teacher"
    if ex.test_type == "mcq":
        results, total = grading.grade_mcq(qs, att.mcq_answers or {})
        feedback, verdict = "", _exam_verdict_t(total, ex.total_marks)
    else:
        results, total, feedback, verdict = grading.grade_subjective(qs, att.answer_image_b64 or "", "image/jpeg")
        if results is None:
            raise HTTPException(400, "AI grading failed: " + (feedback or "unknown error") + " -- you can use Grade Manually instead.")
        verdict = verdict or _exam_verdict_t(total, ex.total_marks)
    db.query(ExamResult).filter(ExamResult.attempt_id == att.id).delete()
    for r in results:
        db.add(ExamResult(attempt_id=att.id, q_no=r["q_no"], marks_awarded=r["marks"],
               max_marks=r["max"], remark=r.get("remark", "")))
    att.total_awarded = total
    att.status = "graded"
    att.graded_at = datetime.utcnow()
    att.verdict = verdict
    att.overall_feedback = feedback or ("Graded by teacher. \u2014 %s" % teacher)
    _notify_exam_result_t(db, att, ex)
    db.commit()
    return {"status": "graded", "total_awarded": total, "verdict": verdict}


# ===================== AI AUTO-MAGIC ENDPOINTS (Phase 2) =====================
@router.get("/ai-format-config")
def teacher_ai_format_config(db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    """v122: teacher exam-builder ke liye AI formatting config (read-only).
    Admin Subjects screen se set hota hai — {'all': bool, 'subjects': [names]}."""
    from models import AppSetting
    import json as _json
    cfg = {"all": False, "subjects": []}
    row = db.query(AppSetting).filter(AppSetting.key == "ai_format_cfg").first()
    if row and row.value:
        try:
            data = _json.loads(row.value)
            cfg["all"] = bool(data.get("all"))
            subs = data.get("subjects") or []
            if isinstance(subs, list):
                cfg["subjects"] = sorted({str(s).strip()[:80] for s in subs if str(s).strip()})
        except Exception:
            pass
    cfg["ai_available"] = bool((_os.environ.get("GEMINI_API_KEY") or "").strip())
    return cfg

@router.post("/ocr-question")
def ocr_question(payload: dict = Body(...), db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    img = payload.get("image_b64") or ""
    if not img:
        raise HTTPException(400, "No image provided")
    res = grading.ocr_extract_question(img, payload.get("test_type", "subjective"),
                                       payload.get("mime_type", "image/jpeg"))
    if res is None:
        raise HTTPException(503, "AI could not read the image. Check GEMINI_API_KEY or try a clearer screenshot.")
    return res

@router.post("/format-text")
def format_text(payload: dict = Body(...), db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    out = grading.format_text_latex(payload.get("text", ""))
    if out is None:
        raise HTTPException(503, "AI formatting is unavailable. Check GEMINI_API_KEY.")
    return {"text": out}

@router.post("/format-text-ai")
def format_text_ai(payload: dict = Body(...), db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    """v117: direct Gemini formatting endpoint with current model names.

    The legacy /format-text route goes through grading.py, whose pinned model
    name may be retired by Google. This endpoint calls the Gemini REST API
    directly with a fallback model chain and the same GEMINI_API_KEY, so AI
    formatting keeps working without touching grading.py.
    """
    # CONNECTION RELEASE: ye endpoint db use nahi karta (sirf auth ke liye tha). Auth ke
    # baad connection request-end tak checked-out reh jaati thi, aur Gemini call 4 models x
    # 30s = 120s tak chal sakta hai -> connection utni der pool se bahar -> QueuePool drain.
    # Isliye slow AI call se PEHLE connection pool me wapas de do.
    try:
        db.close()
    except Exception:
        pass
    import os
    import urllib.request
    import urllib.error

    text = str((payload or {}).get("text") or "").strip()
    if not text:
        raise HTTPException(400, "No text provided")
    if len(text) > 8000:
        raise HTTPException(400, "Text too long (max 8000 characters)")

    api_key = (os.environ.get("GEMINI_API_KEY") or "").strip()
    if not api_key:
        raise HTTPException(503, "GEMINI_API_KEY is not set on the server")

    prompt = (
        "You are a formatting engine for a school exam portal covering ALL subjects "
        "(Physics, Chemistry, Biology, Maths, Social Science, English, Accountancy, etc.). "
        "Rewrite the teacher's raw text as clean, display-ready content.\n"
        "RULES:\n"
        "1. Convert every mathematical expression into LaTeX wrapped in single $...$ (use $$...$$ only for a full-line display equation).\n"
        "2. Fractions use \\frac{num}{den}; roots use \\sqrt{...}; powers use ^{...}; subscripts use _{...}; integrals use \\int.\n"
        "3. Matrices and determinants use \\begin{bmatrix} ... \\end{bmatrix} (pmatrix/vmatrix if the source implies them).\n"
        "4. Units are upright, e.g. $\\text{cm}^{3}$ or $\\text{m}^{2}$.\n"
        "5. If the pieces of one formula are scattered across separate lines (integral sign, denominator, numerator), reassemble them into ONE correct LaTeX expression in the intended order.\n"
        "6. Chemistry: use \\\\ce{...} (mhchem) for formulae/equations, e.g. $\\\\ce{2H2 + O2 -> 2H2O}$; keep states (s)(l)(g)(aq).\n"
        "7. TABLES (Match the following / Differentiate between / Compare / any 2-3 column table): output ONE block as $\\\\begin{array}{l|l}\\\\hline \\\\colorbox{#dce8f8}{\\\\text{\\\\textbf{Header-1}}} & \\\\colorbox{#dce8f8}{\\\\text{\\\\textbf{Header-2}}} \\\\\\\\ \\\\hline cell & cell \\\\\\\\ \\\\hline ... \\\\end{array}$ — one column per group, one row per item. Do NOT add an empty spacer column.\n"
        "8. STRUCTURED ANSWERS (several named items/types/features, e.g. the five kingdoms, differences, points): put EACH item on its OWN line as a bullet starting with '- ' and bold the key term, e.g. '- **Monera:** Prokaryotic, unicellular ...'.\n"
        "9. Put 'Step 1:', 'Step 2:', 'Formula:', 'Substitute:', 'Answer:', 'Therefore', '(i)', '(ii)' etc. on their own lines.\n"
        "10. NEVER change the meaning, numbers, language (keep Hindi as Hindi, English as English), or option labels (A)(B)(C)(D). Only fix structure and formatting.\n"
        "11. Preserve existing markdown (**bold**, __underline__) and standalone OR lines.\n"
        "12. Output ONLY the rewritten text. No preamble, no code fences, no explanation.\n\n"
        "RAW TEXT:\n"
        + text
    )
    body = {
        "contents": [{"parts": [{"text": prompt}]}],
        # v118: temperature/top_p/top_k are deprecated on Gemini 3.x models — omit them
        "generationConfig": {"maxOutputTokens": 4096},
    }
    # v118: current model chain (gemini-2.0-flash was shut down by Google in Jun 2026).
    # Busy/quota (429) or retired (404) -> automatically tries the next model.
    # Ops override: set GEMINI_MODELS="model-a,model-b" to pin your own chain.
    models_env = (os.environ.get("GEMINI_MODELS") or "").strip()
    if models_env:
        models = [m.strip() for m in models_env.split(",") if m.strip()]
    else:
        models = ["gemini-3.6-flash", "gemini-3.5-flash", "gemini-2.5-flash", "gemini-3.5-flash-lite"]
    last_err = "no response"
    for model in models:
        url = "https://generativelanguage.googleapis.com/v1beta/models/{}:generateContent?key={}".format(model, api_key)
        req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"),
                                     headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = json.loads(resp.read().decode("utf-8", "ignore"))
            parts = ((data.get("candidates") or [{}])[0].get("content") or {}).get("parts") or []
            out = "".join(str(p.get("text") or "") for p in parts).strip()
            out = re.sub(r"^```[a-zA-Z]*\s*|\s*```$", "", out).strip()
            if not out:
                last_err = "empty response"
                continue
            return {"text": out, "model": model}
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = e.read().decode("utf-8", "ignore")[:400]
            except Exception:
                pass
            if e.code == 403 or (e.code == 400 and "API key" in detail):
                raise HTTPException(503, "GEMINI_API_KEY is invalid or blocked by Google")
            last_err = "{} HTTP {}".format(model, e.code)
            continue  # 404/429 etc -> try the next model
        except Exception as e:
            last_err = "{} {}".format(model, type(e).__name__)
            continue
    raise HTTPException(503, "AI formatting failed ({})".format(last_err))


@router.post("/ocr-question-ai")
def ocr_question_ai(payload: dict = Body(...), db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    """v163: screenshot -> Gemini VISION se EXACT question text (clean LaTeX). PYQ
    integral/fraction jaise cases me copy-paste tootta hai; screenshot bulletproof hai.
    Direct Gemini call (grading.py bypass) + model fallback chain."""
    # CONNECTION RELEASE: db use nahi hota (sirf auth). Slow Gemini VISION call (4 models x
    # 40s = 160s tak) se PEHLE connection pool me wapas -> QueuePool drain nahi hota.
    try:
        db.close()
    except Exception:
        pass
    import os, urllib.request, urllib.error
    img = str((payload or {}).get("image_b64") or "")
    mime = str((payload or {}).get("mime_type") or "image/jpeg")
    if not img:
        raise HTTPException(400, "No image provided")
    if img.startswith("data:"):
        c = img.find(",")
        if c >= 0:
            head = img[:c]
            img = img[c + 1:]
            m = re.search(r"data:([^;]+)", head)
            if m:
                mime = m.group(1)
    api_key = (os.environ.get("GEMINI_API_KEY") or "").strip()
    if not api_key:
        raise HTTPException(503, "GEMINI_API_KEY is not set on the server")
    prompt = (
        "You are reading a question from a screenshot for a school exam portal. "
        "Output the EXACT question shown, with EVERY mathematical expression in clean LaTeX wrapped in $...$.\n"
        "RULES:\n"
        "1. Reproduce fractions and roots EXACTLY as displayed. A fraction stays a fraction: e.g. the integral of 1 over root(16 - x^2) is $\\\\int \\\\frac{dx}{\\\\sqrt{16-x^{2}}}$ (NEVER flatten it to $\\\\int(16-x^2)dx$).\n"
        "2. \\\\frac{num}{den} for fractions, \\\\sqrt{...} / \\\\sqrt[n]{...} for roots, ^{...} powers, _{...} subscripts, \\\\int / \\\\sum / \\\\lim, \\\\ce{...} for chemistry.\n"
        "3. Keep the exact numbers, symbols, language (Hindi stays Hindi), and option labels (A)(B)(C)(D) — put each option on its own line.\n"
        "4. If it is a match-the-following / difference table, output it as $\\\\begin{array}{l|l}\\\\hline Header-1 & Header-2 \\\\\\\\ \\\\hline a & b \\\\\\\\ \\\\hline \\\\end{array}$.\n"
        "5. Output ONLY the question text — no preamble, no explanation, no code fences."
    )
    body = {
        "contents": [{"parts": [{"text": prompt},
                                 {"inline_data": {"mime_type": mime, "data": img}}]}],
        "generationConfig": {"maxOutputTokens": 4096},
    }
    models_env = (os.environ.get("GEMINI_MODELS") or "").strip()
    models = [m.strip() for m in models_env.split(",") if m.strip()] if models_env else \
        ["gemini-3.6-flash", "gemini-3.5-flash", "gemini-2.5-flash", "gemini-3.5-flash-lite"]
    last_err = "no response"
    for model in models:
        url = "https://generativelanguage.googleapis.com/v1beta/models/{}:generateContent?key={}".format(model, api_key)
        req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"),
                                     headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=40) as resp:
                data = json.loads(resp.read().decode("utf-8", "ignore"))
            parts = ((data.get("candidates") or [{}])[0].get("content") or {}).get("parts") or []
            out = "".join(str(p.get("text") or "") for p in parts).strip()
            out = re.sub(r"^```[a-zA-Z]*\s*|\s*```$", "", out).strip()
            if not out:
                last_err = "empty response"
                continue
            return {"text": out, "model": model}
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = e.read().decode("utf-8", "ignore")[:400]
            except Exception:
                pass
            if e.code == 403 or (e.code == 400 and "API key" in detail):
                raise HTTPException(503, "GEMINI_API_KEY is invalid or blocked by Google")
            last_err = "{} HTTP {}".format(model, e.code)
            continue
        except Exception as e:
            last_err = "{} {}".format(model, type(e).__name__)
            continue
    raise HTTPException(503, "AI could not read the screenshot ({})".format(last_err))

@router.post("/parse-exam-docx")
async def parse_exam_docx(file: UploadFile = File(...), test_type: str = Form("subjective"),
                          db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    import io
    try:
        from docx import Document
    except Exception:
        raise HTTPException(503, "Word parsing is not enabled on the server (add python-docx to requirements.txt).")
    data = await file.read()
    try:
        doc = Document(io.BytesIO(data))
    except Exception:
        raise HTTPException(400, "Could not open the Word file. Please upload a valid .docx file.")
    full = "\n".join(p.text for p in doc.paragraphs if p.text and p.text.strip())
    # also pull text from tables
    for tb in doc.tables:
        for row in tb.rows:
            cells = [c.text.strip() for c in row.cells if c.text and c.text.strip()]
            if cells:
                full += "\n" + " | ".join(cells)
    if not full.strip():
        raise HTTPException(400, "The Word file appears to be empty.")
    qs = grading.local_structure_questions(full, test_type)
    if qs is None:
        raise HTTPException(400, grading.LAST_ERROR or "Could not read questions from the document.")
    return {"questions": qs, "count": len(qs)}


@router.post("/parse-exam-pdf")
async def parse_exam_pdf(file: UploadFile = File(...), test_type: str = Form("subjective"),
                         db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    """Extract questions + answers from an uploaded PDF question paper."""
    import io
    data = await file.read()
    full = ""
    # try PyMuPDF first, then pdfplumber as a fallback
    try:
        import fitz
        doc = fitz.open(stream=data, filetype="pdf")
        full = "\n".join(page.get_text() for page in doc)
        doc.close()
    except Exception:
        try:
            import pdfplumber
            with pdfplumber.open(io.BytesIO(data)) as pdf:
                full = "\n".join((pg.extract_text() or "") for pg in pdf.pages)
        except Exception:
            raise HTTPException(503, "PDF parsing is not enabled on the server (add pymupdf to requirements.txt).")
    if not full.strip():
        raise HTTPException(400, "Could not read any text from this PDF. If it is a scanned image, please use a text PDF or the screenshot auto-fill.")
    qs = grading.local_structure_questions(full, test_type)
    if qs is None:
        raise HTTPException(400, grading.LAST_ERROR or "Could not read questions from the PDF.")
    return {"questions": qs, "count": len(qs), "note": grading.LAST_ERROR or None}


def _mark_viewed(db, attempt_id):
    # A slow preview must not revert an already graded submission.
    db.query(ExamAttempt).filter(ExamAttempt.id == attempt_id,
        ExamAttempt.status == "grading", ExamAttempt.reupload_allowed.isnot(True)
    ).update({ExamAttempt.status: "marking"}, synchronize_session=False)
    db.commit()


@router.get("/attempt/{attempt_id}/answer")
def attempt_answer_image(attempt_id: int, db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    _ensure_exam_columns(db)
    tp = get_teacher_profile(current_user, db)
    # Select only the requested answer once, without also loading both exam PDFs.
    att = (db.query(ExamAttempt.id, ExamAttempt.student_name, ExamAttempt.status, ExamAttempt.answer_image_b64)
           .join(Exam, Exam.id == ExamAttempt.exam_id)
           .filter(ExamAttempt.id == attempt_id, Exam.teacher_id == tp.id).first())
    if not att:
        raise HTTPException(404, "Submission not found in your tests.")
    if not att.answer_image_b64:
        raise HTTPException(404, "No answer sheet uploaded")
    if att.status == "grading":
        _mark_viewed(db, att.id)
    title = "".join(c for c in (att.student_name or "") if c.isalnum() or c in " -_").strip()
    safe = title.encode("ascii", "ignore").decode().strip()[:80] or "student"
    # BULLETPROOF: viewer (openDocViewer) answer sheet ko fetch() se load karta hai. CDN par 302
    # redirect karte to cross-origin fetch pe CORS headers na hone se "Preview couldn't load" aata
    # aur download corrupt hota (1-2 ghante baad edge-cache expire hote hi). Isliye HAMESHA
    # same-origin stream + sniff: server authenticated R2 read karke asal bytes (magic-byte validated)
    # bhejta -> CORS/rate-limit/galat content-type — teeno khatam, kabhi fail/corrupt nahi.
    try:
        return __import__("r2_storage").proxy_response(att.answer_image_b64, "image/jpeg",
                                                       "answer-" + safe, False, sniff=True, force_proxy=True)
    except Exception:
        raise HTTPException(400, "The uploaded answer sheet could not be read. Ask the student to upload it again.")


@router.post("/attempt/{attempt_id}/allow-reupload")
def allow_attempt_reupload(attempt_id: int, payload: dict = Body(...),
                           db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    """Ek SINGLE student ko uski answer sheet dubara upload karne ki permission do, ek remark
    (reason) ke saath. Remark student ko test par + notification me dikhta hai, aur teacher
    portal par us student ke neeche bhi. (e.g. 'Poora PDF nahi, sirf 1 image upload hui thi.')"""
    _ensure_exam_columns(db)
    tp = get_teacher_profile(current_user, db)
    att = db.query(ExamAttempt).filter(ExamAttempt.id == attempt_id).first()
    if not att:
        raise HTTPException(404, "Attempt not found")
    ex = db.query(Exam).filter(Exam.id == att.exam_id, Exam.teacher_id == tp.id).first()
    if not ex:
        raise HTTPException(403, "Not your test")
    remark = (payload.get("remark") or "").strip()
    if not remark:
        raise HTTPException(400, "Please write a short remark (reason) for allowing re-upload.")
    att.reupload_allowed = True
    att.reupload_remark = remark
    att.status = "grading"   # wapas 'teacher ke paas' wali state; purani sheet re-upload par replace hogi
    # student ko notification — remark ke saath
    from models import StudentProfile
    sp = db.query(StudentProfile).filter(StudentProfile.id == att.student_id).first()
    if sp and getattr(sp, "user_id", None):
        try:
            notify(db, sp.user_id,
                   "\U0001f4e4 Re-upload allowed: " + (ex.title or ex.subject or "Test"),
                   "Your teacher has allowed you to upload your answer sheet again. "
                   "Reason: " + remark + " — please open the test and upload your complete answer sheet.",
                   "exam")
        except Exception:
            pass
    db.commit()
    return {"ok": True, "attempt_id": att.id, "reupload_remark": remark}


@router.post("/attempt/{attempt_id}/allow-retake")
def allow_attempt_retake(attempt_id: int, payload: dict = Body(...),
                         db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    """OBJECTIVE (MCQ) test: ek single student ko fresh RETAKE ki permission do (ya band karo).
    reupload_allowed=True hone par student exam GET ka already_submitted False ho jaata hai ->
    student dubara test de sakta hai; naya submit purane attempt ko replace kar deta hai. Status
    'graded' hi rehta hai taaki retake se pehle result dikhe. Reason optional. allow=false -> band."""
    _ensure_exam_columns(db)
    tp = get_teacher_profile(current_user, db)
    att = db.query(ExamAttempt).filter(ExamAttempt.id == attempt_id).first()
    if not att:
        raise HTTPException(404, "Attempt not found")
    ex = db.query(Exam).filter(Exam.id == att.exam_id, Exam.teacher_id == tp.id).first()
    if not ex:
        raise HTTPException(403, "Not your test")
    allow = bool((payload or {}).get("allow", True))
    remark = ((payload or {}).get("remark") or "").strip()
    att.reupload_allowed = allow
    att.reupload_remark = (remark or None) if allow else None
    if allow:
        from models import StudentProfile
        sp = db.query(StudentProfile).filter(StudentProfile.id == att.student_id).first()
        if sp and getattr(sp, "user_id", None):
            try:
                notify(db, sp.user_id,
                       "\U0001f504 Retake allowed: " + (ex.title or ex.subject or "Test"),
                       "Your teacher has allowed you to retake this test. " +
                       (("Reason: " + remark + ". ") if remark else "") +
                       "Open it to attempt fresh — your new score will replace the old one.",
                       "exam")
            except Exception:
                pass
    db.commit()
    return {"ok": True, "attempt_id": att.id, "reupload_allowed": allow}


@router.get("/attempt/{attempt_id}/grading-sheet")
def attempt_grading_sheet(attempt_id: int, response: Response, ids: str = "",
                          db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    from exam_marks import grading_sheet
    _ensure_exam_columns(db)
    response.headers["Cache-Control"] = "private, no-store"
    return grading_sheet(db, get_teacher_profile(current_user, db), attempt_id, ids)


@router.post("/attempt/{attempt_id}/grade-manual")
def grade_attempt_manual(attempt_id: int, payload: dict = Body(...),
                         db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    from exam_marks import publish_manual
    _ensure_exam_columns(db)
    return publish_manual(db, get_teacher_profile(current_user, db), attempt_id, payload)


@router.get("/ai-status")
def ai_status(current_user=Depends(get_teacher)):
    return grading.ai_status()


# ============================================================
#  SMART LECTURE VERIFICATION — TEACHER SIDE
# ============================================================
from models import Lecture, LectureQuestion, StudentProfile

_LQ_TYPES = {"mcq", "image_mcq", "numerical", "fill_blank", "true_false"}


@router.get("/timetable-entries-lite")
def teacher_tt_entries_lite(db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    """Timetable entries a lecture report can optionally be linked to. Matches by
    the teacher's own entries AND by their subjects, so linking works even when
    an entry was created without a teacher_id."""
    tp = get_teacher_profile(current_user, db)
    from models import TimetableEntry as T
    from sqlalchemy import or_
    names = list(_subj_scope_for(db, T, tp.subjects or []))
    rows = (db.query(T).options(defer(T.shift_plan)).filter(
        T.archive_gen_id.is_(None), T.linked_test_id.is_(None),
        or_(T.teacher_id == tp.id, (T.teacher_id.is_(None) & T.subject.in_(names))))
        .order_by(T.entry_date.desc(), T.id.desc()).all())
    out = [{"id": e.id, "subject": e.subject, "chapter": e.chapter, "part": e.part,
            "date": str(e.entry_date) if e.entry_date else None, "time": clock_display(e.time_text),
            "class_name": e.class_name, "batch_id": e.batch_id}
           for e in _tt_running(db, rows) if _can_delete_schedule(tp, e) and e.entry_type not in ("test", "exam", "event")
           and not _tt_is_test_entry(e)]
    return _tag_tt_batches(db, out)


def _lec_cls5(x):
    """lectures.class_level is VARCHAR(5) (meant for '10' / '12'). Timetable
    class_name can be 'Class 10' (8 chars) — inserting it raw makes MySQL strict
    mode reject the whole class report (error 1406, "Data too long"). Normalize:
    first digit run wins ('Class 10' -> '10'); no digits -> raw, truncated;
    empty -> None. Result can never exceed 5 chars."""
    import re as _re
    raw = str(x or "").strip()
    if not raw:
        return None
    m = _re.search(r"\d+", raw)
    return (m.group(0) if m else raw)[:5]


@router.post("/lecture")
async def create_lecture(payload: dict = Body(...), background_tasks: BackgroundTasks = None,
                         db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    try:
        return _save_lecture(payload, background_tasks, db, current_user)
    except Exception:
        db.rollback()
        raise


def _save_lecture(payload, background_tasks, db, current_user, *, staged=False, selected=None):
    """Publish a lecture report (summary + class notes). v98: verification
    questions removed — students mark the lecture done directly, so an empty
    question set is fine."""
    tp = get_teacher_profile(current_user, db)
    subject = (payload.get("subject") or "").strip()
    if not subject:
        raise HTTPException(400, "Subject is required")
    qs = payload.get("questions") or []
    valid_qs = [q for q in qs if (q.get("question") or "").strip() and (q.get("qtype") in _LQ_TYPES)]

    _te2 = None
    manual = None
    if "audience_batches" in payload:
        if "batch_selection" in payload or payload.get("timetable_entry_id"):
            raise HTTPException(400, "Choose either a timetable class or standalone batches.")
        if not payload.get("pdf_b64"):
            raise HTTPException(400, "Attach the lecture notes PDF.")
        manual = _et14_manual(db, tp, payload)
        if not manual:
            raise HTTPException(400, "Choose at least one batch.")
    if "batch_selection" in payload and not payload.get("timetable_entry_id"):
        raise HTTPException(400, "Choose the timetable entry again.")
    if payload.get("timetable_entry_id"):
        from models import TimetableEntry as T
        try:
            entry_id = int(payload["timetable_entry_id"])
        except (TypeError, ValueError):
            raise HTTPException(400, "Select a valid timetable entry")
        if "batch_selection" in payload:
            selected = _et14_select(db, tp, entry_id, "lecture", payload)
        _te2 = (selected[0] if selected is not None
                else db.query(T).filter(T.id == entry_id).with_for_update().first())
        if (not _can_delete_schedule(tp, _te2) or not _subj_eq(subject, _te2.subject)
                or not _tt_running(db, [_te2])):
            raise HTTPException(404, "Timetable entry no longer available for this batch")
    _cls_fixed = _subj_class_digits(db, subject)
    _eff_cls = ((_te2.class_name if _te2 else "") or
                ("Class " + _cls_fixed if _cls_fixed else (payload.get("class_level") or "").strip()))

    scoped = selected is not None or manual is not None
    levels = {b.id: b.class_level for b in (manual or [])}
    if manual and _cls_digits_t(_eff_cls) and any(
            _cls_digits_t(level) and _cls_digits_t(level) != _cls_digits_t(_eff_cls) for level in levels.values()):
        raise HTTPException(400, "Choose batches for the selected class or clear the class for a shared subject.")
    def _destination_class(bid, target):
        if target is not None:
            return target.class_name or _eff_cls
        if manual is not None and not _eff_cls and levels.get(bid):
            return "Class " + str(levels[bid])
        return _eff_cls

    # A scoped submission stores the very same URL (or local base64 fallback)
    # on the lecture and each selected material. No second upload or SQL copy
    # of the uncompressed original in the lecture when R2 is available.
    def _lecture_file(value):
        if not value or not scoped:
            return value or None
        try:
            if not isinstance(value, str) or len(value) > 28_000_000:
                raise ValueError
            raw = base64.b64decode(value.split(",", 1)[-1], validate=True)
            if len(raw) > 20 * 1024 * 1024 or b"%PDF-" not in raw[:1024]:
                raise ValueError
            del raw
        except (TypeError, ValueError):
            raise HTTPException(400, "Choose a valid PDF up to 20 MB.")
        stored = __import__("r2_storage").normalize(value, "materials", "application/pdf")
        if not stored:
            raise HTTPException(503, "The PDF could not be saved. Please retry.")
        return stored

    lec = Lecture(
        teacher_id=tp.id, teacher_name=(current_user.name or ""),
        subject=subject, class_level=_lec_cls5(_eff_cls),
        chapter=(payload.get("chapter") or None), part=(payload.get("part") or None),
        title=(payload.get("title") or (subject + " Lecture")),
        timetable_entry_id=(payload.get("timetable_entry_id") or None),
        summary=(payload.get("summary") or None), homework=(payload.get("homework") or None),
        pdf_b64=_lecture_file(payload.get("pdf_b64")), pdf_filename=(payload.get("pdf_filename") or None),
        dpp_b64=_lecture_file(payload.get("dpp_b64")), dpp_filename=(payload.get("dpp_filename") or None),
        is_active=True,
    )
    from datetime import date as _date
    ld = payload.get("lecture_date")
    if ld:
        try:
            lec.lecture_date = _date.fromisoformat(ld)
        except Exception:
            pass
    if (staged or selected is not None) and lec.chapter and len(lec.chapter) > 200:
        lec.chapter = lec.chapter[:199] + "…"
    db.add(lec); db.flush()

    # Mirror the uploads into Materials so students find them under Study Material
    # and view/download analytics work exactly like any other material.
    from models import Material
    # A lecture uploaded from a linked batch can use the original report too.
    # Verify each destination again. A stale entry must never become a global upload.
    targets = {None: None}
    if selected is not None:
        targets = {row.batch_id: row for row in selected}
        if len(targets) != len(selected):
            raise HTTPException(409, "Select only one class per batch.")
    elif manual is not None:
        targets = {batch.id: None for batch in manual}
    elif _te2 is not None:
        targets = {_te2.batch_id: _te2 if staged else None}
        if (_te2.completed and (payload.get("chapter") or "").strip().casefold() == (_te2.chapter or "").strip().casefold()
                and (payload.get("part") or "").strip().casefold() == (_te2.part or "").strip().casefold()):
            for linked in _tt_report_members(db, tp, _te2):
                targets[linked.batch_id] = linked
    notes = {}
    def _mk(kind, b64, fname):
        if not b64:
            return
        stored = b64 if scoped else __import__("r2_storage").normalize(b64, "materials", "application/pdf")
        if (staged or scoped) and not stored:
            raise HTTPException(503, "Notes could not be saved. Please retry.")
        # One copy per destination. Reuse the stored file and preserve the
        # original class/part on standalone lecture uploads.
        for _bid, target in targets.items():
            use_schedule = target is not None
            row = Material(
                teacher_id=tp.id, teacher_name=(current_user.name or ""),
                subject=subject, class_name=_destination_class(_bid, target) or None,
                chapter=(target.chapter if use_schedule else payload.get("chapter")) or None,
                part=(target.part if use_schedule else payload.get("part")) or None,
                material_type=kind, title=(lec.title or subject)[:200],
                batch_id=_bid,
                filename=(fname or ("%s.pdf" % kind))[:200], content_b64=stored)
            db.add(row)
            if kind == "notes":
                notes[_bid] = row
    _mk("notes", lec.pdf_b64, lec.pdf_filename)
    _mk("dpp", lec.dpp_b64, lec.dpp_filename)
    db.flush()
    if scoped:
        for bid, target in targets.items():
            if bid is None:
                continue  # existing global timetable, not a batch
            db.add(LectureAudience(lecture_id=lec.id, batch_id=bid,
                entry_id=target.id if target else None,
                notes_id=notes[bid].id if bid in notes else None,
                grade=_lec_cls5(_destination_class(bid, target))))

    for q in valid_qs:
        db.add(LectureQuestion(
            lecture_id=lec.id, qtype=q.get("qtype"),
            question=(q.get("question") or ""), question_hi=(q.get("question_hi") or None),
            image_b64=_r2img(q.get("image_b64")),
            options=(q.get("options") or None), options_hi=(q.get("options_hi") or None),
            option_images=(q.get("option_images") or None),
            correct=str(q.get("correct") if q.get("correct") is not None else ""),
            tolerance=(float(q["tolerance"]) if q.get("tolerance") not in (None, "") else None),
        ))
    # Snapshot only IDs and grades, reusing the material destinations. Do not
    # rely on ORM instances or a query by display name after the request closes.
    destinations = None
    if manual is not None or (_te2 is not None and _te2.batch_id is not None):
        destinations = [(bid, _destination_class(bid, target))
                        for bid, target in targets.items() if bid is not None]
    if staged:
        db.flush()
        return {"id": lec.id, "destinations": destinations}
    db.commit(); db.refresh(lec)

    # notify students of this subject in the background (fast response)
    if background_tasks is not None:
        background_tasks.add_task(_notify_lecture_students, subject, lec.title,
                                  current_user.name, destinations)
    return {"id": lec.id, "message": "Lecture report published", "updated": len(targets)}


def _notify_lecture_students(subject, title, teacher_name, destinations=None):
    from database import SessionLocal
    db = SessionLocal()
    try:
        for uid in _tt_alert_user_ids(db, subject, destinations):
            notify(db, uid, "\U0001F4DA New Lecture: %s" % subject,
                   "%s ne '%s' ka lecture report daala hai. Mark it done to verify." % (teacher_name, title),
                   "lecture")
        db.commit()
    except Exception:
        db.rollback()
    finally:
        db.close()


@router.get("/lectures")
def teacher_lectures(db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    tp = _teacher_report_profile(db, current_user)
    from models import LectureVerification
    lecs = (db.query(Lecture, func.length(Lecture.pdf_b64), func.length(Lecture.dpp_b64))
            .options(defer(Lecture.pdf_b64), defer(Lecture.dpp_b64))
            .filter(Lecture.teacher_id == tp.id).order_by(Lecture.created_at.desc(), Lecture.id.desc()).all())
    if not lecs:
        return []
    ids = [lec.id for lec, _, _ in lecs]
    questions, attempts, verified_counts = {}, {}, {}
    for offset in range(0, len(ids), 800):
        chunk = ids[offset:offset + 800]
        questions.update(db.query(LectureQuestion.lecture_id, func.count(LectureQuestion.id))
                         .filter(LectureQuestion.lecture_id.in_(chunk))
                         .group_by(LectureQuestion.lecture_id).all())
        for lid, status, count in (db.query(LectureVerification.lecture_id, LectureVerification.status,
                                            func.count(LectureVerification.id))
                                    .filter(LectureVerification.lecture_id.in_(chunk))
                                    .group_by(LectureVerification.lecture_id, LectureVerification.status)):
            attempts[lid] = attempts.get(lid, 0) + count
            if status == "verified":
                verified_counts[lid] = count
    out = []
    for l, pdf_size, dpp_size in lecs:
        nq = questions.get(l.id, 0)
        verified = verified_counts.get(l.id, 0)
        attempted = attempts.get(l.id, 0)
        out.append({"id": l.id, "title": l.title, "subject": l.subject, "chapter": l.chapter,
                    "date": str(l.lecture_date) if l.lecture_date else str(l.created_at)[:10],
                    "questions": nq, "verified": verified, "attempted": attempted,
                    "has_pdf": bool(pdf_size), "has_dpp": bool(dpp_size), "is_active": l.is_active})
    return out


@router.delete("/lecture/{lecture_id}")
def delete_lecture(lecture_id: int, db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    tp = get_teacher_profile(current_user, db)
    lec = db.query(Lecture).options(defer(Lecture.pdf_b64), defer(Lecture.dpp_b64)).filter(Lecture.id == lecture_id, Lecture.teacher_id == tp.id).first()
    if not lec:
        raise HTTPException(404, "Lecture not found")
    lec.is_active = False
    db.commit()
    return {"message": "Lecture removed"}


# ===================================================================== CLASS REPORTS
# Delay tracking + teaching-hours analytics, computed from the timetable's
# scheduled slot (time_text) vs what the teacher actually reported (start_time).


def _parse_hhmm(s):
    return clock_start(s)


def _slot_start(time_text):
    return clock_start(time_text)


def _delay_of(e):
    """Minutes the class started late (negative = early). None when unknown."""
    sched = _slot_start(getattr(e, "time_text", None))
    actual = _parse_hhmm(getattr(e, "start_time", None))
    if sched is None or actual is None:
        return None
    return actual - sched


def _duration_of(e):
    a = _parse_hhmm(getattr(e, "start_time", None))
    b = _parse_hhmm(getattr(e, "end_time", None))
    if a is None or b is None:
        return 0
    d = b - a
    if d < 0:
        d += 24 * 60          # crossed midnight
    return d if 0 < d <= 6 * 60 else 0


def _delay_band(d):
    if d is None:
        return "unknown"
    if d <= 5:
        return "ontime"       # up to 5 min = on time
    if d <= 15:
        return "minor"
    return "late"


def _report_rows(db, subjects, teacher_map=None, tp=None):
    from models import TimetableEntry
    q = db.query(TimetableEntry).filter(TimetableEntry.completed == True,
                                        TimetableEntry.entry_type == "chapter")
    # SAME-TIME MULTI-BATCH: mirror (sister-batch) classes report-list/hours me double na aayein
    if hasattr(TimetableEntry, "mirror_of_id"):
        q = q.filter(TimetableEntry.mirror_of_id.is_(None))
    if subjects is not None:
        if not subjects:
            return []
        q = q.filter(TimetableEntry.subject.in_(subjects))
    es = q.order_by(TimetableEntry.entry_date.desc()).limit(300).all()
    # Teacher view (tp diya) -> sirf uski class(es). Admin (tp=None) -> sab subjects/classes.
    if tp is not None:
        es = _class_filter(tp, es)
    rows = []
    for e in es:
        d = _delay_of(e)
        rows.append({
            "id": e.id, "subject": e.subject, "chapter": e.chapter, "part": e.part,
            "date": str(e.entry_date) if e.entry_date else None,
            "scheduled": clock_display(e.time_text), "start_time": clock_display(e.start_time), "end_time": clock_display(e.end_time),
            "delay_min": d, "delay_band": _delay_band(d),
            "duration_min": _duration_of(e),
            "topic_covered": e.topic_covered, "homework": e.homework,
            "dpp_given": bool(e.dpp_given), "remarks": e.remarks,
            "teacher_id": e.teacher_id,
            "teacher_name": (teacher_map or {}).get(e.teacher_id, ""),
        })
    return rows


def _report_summary(rows):
    today = ist_today()
    week_start = today - timedelta(days=today.weekday())
    month_start = date(today.year, today.month, 1)
    by_subject = {}
    wk_min = mo_min = 0
    delays = [r["delay_min"] for r in rows if r["delay_min"] is not None]
    bands = {"ontime": 0, "minor": 0, "late": 0}
    for r in rows:
        bands[r["delay_band"]] = bands.get(r["delay_band"], 0) + (1 if r["delay_band"] in bands else 0)
        if not r["date"]:
            continue
        try:
            d = date.fromisoformat(r["date"])
        except Exception:
            continue
        s = by_subject.setdefault(r["subject"], {"subject": r["subject"], "classes": 0,
                                                 "week_min": 0, "month_min": 0, "total_min": 0})
        s["classes"] += 1
        s["total_min"] += r["duration_min"]
        if d >= week_start:
            s["week_min"] += r["duration_min"]; wk_min += r["duration_min"]
        if d >= month_start:
            s["month_min"] += r["duration_min"]; mo_min += r["duration_min"]
    return {
        "week_hours": round(wk_min / 60.0, 1),
        "month_hours": round(mo_min / 60.0, 1),
        "classes_done": len(rows),
        "avg_delay": (round(sum(delays) / len(delays)) if delays else None),
        "on_time_pct": (round(bands["ontime"] * 100 / len(delays)) if delays else None),
        "bands": bands,
        "by_subject": sorted(by_subject.values(), key=lambda x: -x["total_min"]),
    }


@router.get("/class-reports")
def teacher_class_reports(db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    """The teacher's own submitted class reports + delay/hours analytics."""
    tp = _teacher_report_profile(db, current_user)
    rows = _report_rows(db, tp.subjects or [], tp=tp)
    return {"summary": _report_summary(rows), "rows": rows[:60]}


@router.get("/my-report")
def teacher_my_report_data(period: str = "month", db: Session = Depends(get_db),
                           current_user=Depends(get_teacher)):
    """Teacher ka apna progress metrics (JSON) — weekly ya monthly."""
    import teacher_report as TR
    tp = get_teacher_profile(current_user, db)
    nm = current_user.name if getattr(current_user, "name", None) else None
    m = TR.collect_teacher_metrics(db, tp.id, nm, "week" if period == "week" else "month")
    return m


@router.get("/my-report-pdf")
def teacher_my_report_pdf(period: str = "month", db: Session = Depends(get_db),
                          current_user=Depends(get_teacher)):
    """Teacher apna premium progress PDF download kar sake (weekly/monthly)."""
    import teacher_report as TR
    tp = get_teacher_profile(current_user, db)
    pdf = TR.build_report_pdf(db, [tp.id], "week" if period == "week" else "month")
    fn = "My_Progress_%s.pdf" % ("weekly" if period == "week" else "monthly")
    return Response(content=pdf, media_type="application/pdf",
                    headers={"Content-Disposition": 'attachment; filename="%s"' % fn})


# ============================================================ MATERIAL ANALYTICS
# Subject -> chapter -> part view of everything uploaded, with view/download
# counts and the actual student lists behind those counts. Shared shape so the
# teacher portal and the admin portal render from the same renderer.

def _material_tree(db, subjects=None, only_batch=None, tp=None, *, admin_summary=False):
    from models import Material, MaterialView, StudentProfile
    q = db.query(Material).options(defer(Material.content_b64)).filter(Material.material_type != "answer")
    if admin_summary:
        q = q.with_entities(Material.id, Material.subject, Material.chapter, Material.part,
                            Material.material_type, Material.category, Material.title,
                            Material.filename, Material.teacher_name, Material.class_name,
                            Material.created_at)
    if subjects is not None:
        if not subjects:
            return []
        _scope = _subj_scope_for(db, Material, subjects)
        q = q.filter(Material.subject.in_(list(_scope)))
    from sqlalchemy import or_ as _or_mt
    # standalone (Crash Course / explicitly standalone) batch -> STRICT: sirf apna content, global kabhi nahi.
    # Ye ek hi baar compute hota hai aur Material + DppPack dono pe lagta hai (dono strict rahein).
    _standalone = False
    if only_batch and only_batch != -1:
        try:
            from models import Batch
            _nm = db.query(Batch.name).filter(Batch.id == only_batch).scalar()
            if _nm and "crash" in _nm.lower():
                _standalone = True
        except Exception:
            pass
        try:
            from models import Batch
            _sv = db.query(Batch.standalone).filter(Batch.id == only_batch).scalar()
            if _sv is not None:
                _standalone = bool(_sv)   # explicit toggle overrides the name heuristic
        except Exception:
            pass
    if only_batch == -1:
        q = q.filter(Material.batch_id.is_(None))   # global/legacy only
    elif only_batch:
        if _standalone:
            q = q.filter(Material.batch_id == only_batch)   # STRICT: sirf iss batch ka
        else:
            q = q.filter(_or_mt(Material.batch_id == only_batch, Material.batch_id.is_(None)))
    mats = q.order_by(Material.created_at.desc()).all()
    ids = [m.id for m in mats]
    views, downloads = {}, {}
    admin_classes = None
    if ids and admin_summary:
        from models import AvailableSubject
        from sqlalchemy import case, func
        # Only return distinct counts for the selected batch. All non-download
        # actions share one view bucket. Include a legacy NULL ID once per bucket,
        # exactly as the original set of student IDs did.
        is_download = case((MaterialView.action == "download", 1), else_=0)
        sid = MaterialView.student_id
        unique = func.count(func.distinct(sid)) + case(
            (func.count(sid) < func.count(MaterialView.id), 1), else_=0)
        grouped = (db.query(MaterialView.material_id, is_download.label("is_download"), unique)
                   .filter(MaterialView.material_id.in_(q.with_entities(Material.id)))
                   .group_by(MaterialView.material_id, "is_download"))
        for mid, downloaded, count in grouped:
            (downloads if downloaded else views)[mid] = int(count)
        # Build the active subject index once rather than loading that table
        # for every individual subject in the Admin tree.
        admin_classes = {}
        try:
            for name, level in (db.query(AvailableSubject.name, AvailableSubject.class_level)
                                .filter(AvailableSubject.is_active == True)):
                level = str(level or "").strip()
                if level in ("10", "12"):
                    admin_classes.setdefault(_subj_norm(name), set()).add(level)
        except Exception:
            admin_classes = {}
    elif ids:
        for v in db.query(MaterialView).filter(MaterialView.material_id.in_(ids)).all():
            d = downloads if v.action == "download" else views
            d.setdefault(v.material_id, set()).add(v.student_id)
    import re as _re
    def _cls_d(x):
        m2 = _re.search(r"\d+", str(x or ""))
        return m2.group(0) if m2 else ""
    # Stored variant naam ('X (229)') ko assigned canonical naam pe lao (teacher scope me)
    _canon = {}
    if subjects:
        try:
            _sc = _scope
            _canon = {_subj_norm(k): v for k, v in _sc.items()}
        except Exception:
            _canon = {}
    def _cn(s):
        return _canon.get(_subj_norm(s), s or "General")
    # v123: single-class subject (Social Science=10, Physics=12) ke purane
    # galat/blank-tagged materials bhi EK hi card me merge ho jaate hain —
    # effective class hamesha official class. Class-split sirf dual-class
    # subjects (English/Hindi/DEO — dono classes me hote hain) ke liye rehta hai.
    _fixed_cls = {}
    for m in mats:
        nm = _cn(m.subject)
        if nm not in _fixed_cls:
            try:
                _fixed_cls[nm] = (_subj_class_digits(db, m.subject, admin_classes=admin_classes)
                                  if admin_summary else _subj_class_digits(db, m.subject))
            except Exception:
                _fixed_cls[nm] = None
    def _ecd(m):
        fx = _fixed_cls.get(_cn(m.subject))
        return fx if fx else _cls_d(getattr(m, "class_name", ""))
    # TEACHER view: sirf UNKI class ka material (dual-class English 10 vs 12 ka content merge
    # na ho — Pooja=Class 12 ko Class 10 ka material/PPT bilkul na dikhe). subject_classes na
    # ho (legacy) -> skip (koi regression nahi). Class pata na chale -> rakho (chhupaao mat).
    _tcmap = _teacher_subj_class_map(tp) if tp is not None else None
    if _tcmap:
        def _mat_cls_ok(mm):
            _a = _tcmap.get(_subj_norm(getattr(mm, "subject", "")))
            if not _a:
                return True
            _d = _ecd(mm)
            return (not _d) or (_d in _a)
        mats = [mm for mm in mats if _mat_cls_ok(mm)]
    # Same-naam subjects (e.g. English / Data Entry Operations) Class 10 & 12 dono
    # me ho to tree me alag-alag node banao: "Subject (Class 10)" / "Subject (Class 12)".
    raw = {}
    for m in mats:
        cd = _ecd(m)
        raw.setdefault(_cn(m.subject), set()).add(cd)
    def _disp(sub, cd):
        cls_set = raw.get(sub) or set()
        real = {c for c in cls_set if c}
        if len(real) > 1 and cd:
            return "%s (Class %s)" % (sub, cd)
        return sub
    tree = {}
    for m in mats:
        cd = _ecd(m)
        label = _disp(_cn(m.subject), cd)
        sub = tree.setdefault(label, {"subject": label, "chapters": {}})
        ch = sub["chapters"].setdefault(m.chapter or "General", {"chapter": m.chapter or "General", "items": []})
        ch["items"].append({
            "id": m.id, "part": m.part or "", "type": m.material_type,
            "category": m.category or "", "title": m.title or "",
            "filename": m.filename or "", "teacher_name": m.teacher_name or "",
            "class_name": getattr(m, "class_name", "") or "",
            "date": str(m.created_at)[:10] if m.created_at else "",
            "views": views.get(m.id, 0) if admin_summary else len(views.get(m.id, ())),
            "downloads": downloads.get(m.id, 0) if admin_summary else len(downloads.get(m.id, ())),
        })
    # v130: editor se bane DPP (DppPack, source='created') bhi Classes Material tree
    # me dikhein taaki wahin se download ho. Poora block guarded — koi error aaye to
    # normal material tree waisa hi rehta hai.
    try:
        from models import DppPack
        _dq = db.query(DppPack).options(defer(DppPack.questions), defer(DppPack.q_pdf), defer(DppPack.s_pdf)).filter(DppPack.source.in_(["created", "uploaded"]))
        # SAME strict batch scoping as Material — warna crash-course/standalone batch me saare
        # global DPP leak ho jaate the (yehi bug tha: notes hat gaye par DPP dikhte rahe).
        if only_batch == -1:
            _dq = _dq.filter(DppPack.batch_id.is_(None))
        elif only_batch:
            if _standalone:
                _dq = _dq.filter(DppPack.batch_id == only_batch)
            else:
                _dq = _dq.filter(_or_mt(DppPack.batch_id == only_batch, DppPack.batch_id.is_(None)))
        _dpacks = _dq.order_by(DppPack.created_at.desc()).all()
        if subjects is not None:
            _allowed = set()
            try:
                _allowed |= {_subj_norm(k) for k in _scope}
            except Exception:
                pass
            _allowed |= {_subj_norm(x) for x in (subjects or [])}
            _dpacks = [pk for pk in _dpacks
                       if _subj_norm(pk.subject) in _allowed or _subj_norm(_cn(pk.subject)) in _allowed]
        if _tcmap:   # teacher ki class ka hi DPP (Class 10 vs 12 merge na ho)
            def _dpp_cls_ok(pk):
                _a = _tcmap.get(_subj_norm(getattr(pk, "subject", "")))
                if not _a:
                    return True
                _d = _fixed_cls.get(_cn(pk.subject)) or _cls_d(getattr(pk, "class_name", ""))
                return (not _d) or (_d in _a)
            _dpacks = [pk for pk in _dpacks if _dpp_cls_ok(pk)]
        for pk in _dpacks:
            nm = _cn(pk.subject)
            cd = _fixed_cls.get(nm) or _cls_d(getattr(pk, "class_name", ""))
            label = _disp(nm, cd)
            sub = tree.setdefault(label, {"subject": label, "chapters": {}})
            ch = sub["chapters"].setdefault(pk.chapter or "General",
                                            {"chapter": pk.chapter or "General", "items": []})
            ch["items"].append({
                "id": None, "dpp_pack_id": pk.id, "part": pk.part or "",
                "type": "dpp", "category": "", "title": pk.title or "",
                "filename": (pk.title or "DPP") + ".pdf", "teacher_name": "",
                "dpp_source": pk.source or "", "dpp_medium": pk.medium or "",
                "class_name": getattr(pk, "class_name", "") or "",
                "date": str(pk.created_at)[:10] if pk.created_at else "",
                "views": int(getattr(pk, "views", 0) or 0),
                "downloads": int(getattr(pk, "downloads", 0) or 0),
            })
    except Exception:
        pass
    out = []
    for s in tree.values():
        chapters = []
        for c in s["chapters"].values():
            c["items"].sort(key=lambda x: (x["part"], x["type"]))
            chapters.append(c)
        chapters.sort(key=lambda c: c["chapter"])
        out.append({"subject": s["subject"], "chapters": chapters})
    out.sort(key=lambda s: s["subject"])
    return out


def _material_audience(db, material_id):
    """Who viewed / downloaded this material."""
    from models import Material, MaterialView, StudentProfile, User
    m = db.query(Material).options(defer(Material.content_b64)).filter(Material.id == material_id).first()
    if not m:
        raise HTTPException(404, "Material not found")
    rows = db.query(MaterialView).filter(MaterialView.material_id == material_id).all()
    sids = list({r.student_id for r in rows})
    smap = {}
    if sids:
        for sp in db.query(StudentProfile).filter(StudentProfile.id.in_(sids)).all():
            smap[sp.id] = (sp.user.name if sp.user else ("Student #%d" % sp.id))
    seen, viewers, downloaders = {}, [], []
    for r in rows:
        nm = smap.get(r.student_id, "Student")
        key = (r.student_id, r.action)
        if key in seen:
            continue
        seen[key] = True
        entry = {"student_id": r.student_id, "name": nm, "at": str(r.created_at)[:16]}
        (downloaders if r.action == "download" else viewers).append(entry)
    return {"material": {"id": m.id, "title": m.title, "type": m.material_type,
                         "subject": m.subject, "chapter": m.chapter, "part": m.part},
            "viewers": viewers, "downloaders": downloaders}


@router.get("/materials-tree")
def teacher_materials_tree(batch: int = 0, db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    tp = _teacher_report_profile(db, current_user)
    # Reuse the projected fields and grouped counts. Retain teacher-specific class,
    # subject and course scoping, including standalone and legacy batches.
    return {"subjects": _material_tree(db, tp.subjects or [], (batch or None), tp=tp, admin_summary=True)}


@router.get("/material/{mid}/audience")
def teacher_material_audience(mid: int, db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    return _material_audience(db, mid)


def _exam_audience(db, exam_id):
    """Kis student ne test open kiya (view) / paper download kiya — engagement popup ke liye.
    Material audience jaisa hi shape return karta hai taaki frontend _paintAudience chal jaaye."""
    from models import Exam, ExamView, ExamAttempt, StudentProfile
    # exam_id ek single id YA list/csv ho sakti hai (grouped test = ek test jo kai batch me diya).
    if isinstance(exam_id, (list, tuple, set)):
        id_list = [int(x) for x in exam_id if str(x).strip().lstrip("-").isdigit()]
    else:
        id_list = [int(x) for x in str(exam_id).split(",") if str(x).strip().lstrip("-").isdigit()]
    id_list = list(dict.fromkeys(id_list))  # de-dup, order preserve
    if not id_list:
        raise HTTPException(404, "Test not found")
    e = db.query(Exam).filter(Exam.id.in_(id_list)).first()
    if not e:
        raise HTTPException(404, "Test not found")
    rows = db.query(ExamView).filter(ExamView.exam_id.in_(id_list)).all()
    # BUG FIX 1: card ka "views" count attempt karne walon ko bhi viewer maanta hai (jisne test
    # diya usne obviously dekha). Pehle ye popup sirf ExamView rows padhta tha -> attempters chhoot
    # jaate the, card par 10 aur popup me 0.
    # BUG FIX 2: grouped test (2 batches) ka card saare batch-copies ke views JOD ke dikhata hai,
    # par popup pehle sirf EK copy padhta tha -> doosri batch ke viewers 0 dikhte the. Ab popup
    # poore group (saare exam ids) ko union karta hai -> count aur list match.
    atts = db.query(ExamAttempt).filter(ExamAttempt.exam_id.in_(id_list)).all()
    name_from_att = {a.student_id: (a.student_name or "") for a in atts if a.student_id}
    sids = list({r.student_id for r in rows} | {a.student_id for a in atts if a.student_id})
    smap = {}
    if sids:
        for sp in db.query(StudentProfile).filter(StudentProfile.id.in_(sids)).all():
            smap[sp.id] = (sp.user.name if sp.user else None)

    def _nm(sid):
        return smap.get(sid) or name_from_att.get(sid) or ("Student #%d" % sid if sid else "Student")

    viewer_at, downloaders, dl_seen = {}, [], set()
    for r in rows:
        if r.action == "download":
            if r.student_id in dl_seen:
                continue
            dl_seen.add(r.student_id)
            downloaders.append({"student_id": r.student_id, "name": _nm(r.student_id), "at": str(r.created_at)[:16]})
        else:
            if r.student_id not in viewer_at:
                viewer_at[r.student_id] = str(r.created_at)[:16]
    for a in atts:
        if a.student_id and a.student_id not in viewer_at:
            viewer_at[a.student_id] = (str(a.submitted_at)[:16] if getattr(a, "submitted_at", None) else "")
    viewers = [{"student_id": sid, "name": _nm(sid), "at": viewer_at[sid]} for sid in viewer_at]
    viewers.sort(key=lambda x: (x["name"] or "").lower())
    downloaders.sort(key=lambda x: (x["name"] or "").lower())
    return {"material": {"id": e.id, "title": (e.title or "Test"), "type": "test",
                         "subject": e.subject, "chapter": None, "part": None},
            "viewers": viewers, "downloaders": downloaders}


@router.get("/exam/{eid}/audience")
def teacher_exam_audience(eid: int, ids: str = "", db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    # ids = grouped test ke saare batch-copy exam ids (csv). Na ho to single eid.
    from models import Exam
    tp = _teacher_report_profile(db, current_user)
    try:
        requested = {int(x) for x in ids.split(",") if x.strip()} if ids.strip() else {eid}
    except ValueError:
        raise HTTPException(422, "Choose a valid test.")
    owned = {n for n, in db.query(Exam.id).filter(Exam.teacher_id == tp.id, Exam.is_active == True,
                                                 Exam.id.in_(requested | {eid}))}
    if not requested or owned != (requested | {eid}):
        raise HTTPException(404, "Test not found")
    return _exam_audience(db, sorted(requested))

# ==================================================================
#  SMART EXTRA CLASS — auto-shift ke saath
#  Teacher extra class daalta hai -> uske baad ki us subject ki saari
#  classes apne aap aage khisak jaati hain (sirf un weekdays par jinpe
#  us subject ki class hoti hai). Session end (default 10 Sept) ke baad
#  jaane par warning + extra weekdays ka suggestion.
# ==================================================================
import os as _os
from datetime import date as _date, timedelta as _td, datetime as _dt2

WEEK = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


def _default_end():
    raw = (_os.getenv("SESSION_END_DATE") or "").strip()
    if raw:
        try:
            return _dt2.strptime(raw, "%Y-%m-%d").date()
        except Exception:
            pass
    today = ist_today()
    end = _date(today.year, 9, 10)          # fallback: 10 September
    if end < today:
        end = _date(today.year + 1, 9, 10)
    return end


def session_end_for(db, subject=None, class_level=None, batch=None):
    """Deadline priority: subject+class > subject > batch > global > default.
    Admin ise Settings -> Session Deadlines me set karta hai."""
    from models import SessionDeadline as _SD
    rows = db.query(_SD).all()
    if not rows:
        return _default_end(), "default"

    def find(scope, key):
        k = (key or "").strip().lower()
        for r in rows:
            if r.scope == scope and (r.key or "").strip().lower() == k:
                return r
        return None

    if subject and class_level:
        r = find("subject", f"{subject}|{class_level}")
        if r:
            return r.end_date, f"{subject} (Class {class_level})"
    if subject:
        r = find("subject", subject)
        if r:
            return r.end_date, subject
    if batch:
        r = find("batch", batch)
        if r:
            return r.end_date, batch
    r = find("global", "")
    if r:
        return r.end_date, "All batches"
    return _default_end(), "default"


def _subject_weekdays(entries):
    """Us subject ki classes kin weekdays par hoti hain (0=Mon)."""
    days = sorted({e.entry_date.weekday() for e in entries if e.entry_date})
    return days or [0, 2, 4]               # fallback: Mon/Wed/Fri


def _next_slots(start_after, weekdays, count, busy_dates):
    """Agli `count` free dates jo `weekdays` par aati hain (busy dates skip)."""
    out, d = [], start_after + _td(days=1)
    guard = 0
    while len(out) < count and guard < 800:
        guard += 1
        if d.weekday() in weekdays and d not in busy_dates:
            out.append(d)
        d += _td(days=1)
    return out


def _cls_norm(s):
    """'Class 12' == '12' == 'XII' na bhi ho to kam se kam number/base match."""
    return re.sub(r"[^0-9a-z]", "", (s or "").lower().replace("class", "").strip())


def _plan_shift(db, tp, subject, new_date, class_name=None, batch_id=None):
    """Preview: extra class ke baad kya-kya shift hoga.
    Scope wahi jo teacher ko timetable me DIKHTA hai — subject-scope (teacher_id
    se nahi) + subject name variants ('English (229)') + optional class filter.
    Warna 'No classes after this date' ka jhootha message aata tha."""
    from models import TimetableEntry
    q = _tt_subject_query(db, tp, subject, batch_id, class_name)
    rows = [row for row in q.filter(TimetableEntry.completed.isnot(True)).all()
            if _can_delete_schedule(tp, row)]
    dated = [e for e in rows if e.entry_date]
    weekdays = _subject_weekdays(dated)

    # jo classes new_date ke din ya uske baad hain, wo ek slot aage khiskengi
    affected = sorted([e for e in dated if e.entry_date >= new_date],
                      key=lambda e: (e.entry_date, e.id))
    # TeacherProfile.batch plain String hai (StudentProfile ka enum nahi) —
    # dono case sambhal lo, warna batch wale teacher ka extra-class 500 deta hai.
    _b = getattr(tp, "batch", None)
    _b = (getattr(_b, "value", None) or _b) or None
    end, end_src = session_end_for(db, subject=subject,
                                   class_level=(dated[0].class_name if dated else None),
                                   batch=_b)
    if not affected:
        return {"shifted": [], "weekdays": [WEEK[i] for i in weekdays], "overflow": False,
                "last_date": None, "session_end": str(end), "deadline_for": end_src}

    busy = {new_date}
    slots = _next_slots(new_date, weekdays, len(affected), busy)
    shifted, last = [], None
    for e, nd in zip(affected, slots):
        shifted.append({"id": e.id, "chapter": e.chapter, "part": e.part or "",
                        "from": str(e.entry_date), "to": str(nd),
                        "day": WEEK[nd.weekday()]})
        last = nd
    overflow = bool(last and last > end)
    # overflow -> baaki weekdays suggest karo (jinpe abhi class nahi hoti)
    free_days = [WEEK[i] for i in range(7) if i not in weekdays and i != 6]
    return {"shifted": shifted, "weekdays": [WEEK[i] for i in weekdays],
            "overflow": overflow, "last_date": str(last) if last else None,
            "session_end": str(end), "deadline_for": end_src, "suggest_days": free_days,
            "over_by": (last - end).days if overflow and last else 0}


@router.post("/extra-class/preview")
def extra_class_preview(payload: dict, db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    """Extra class daalne se pehle dikhao ki kitni classes shift hongi."""
    tp = get_teacher_profile(current_user, db)
    subject = (payload.get("subject") or "").strip()
    if subject not in (tp.subjects or []):
        raise HTTPException(status_code=400, detail="This is not your subject")
    try:
        nd = _dt2.strptime(payload["date"], "%Y-%m-%d").date()
    except Exception:
        raise HTTPException(status_code=400, detail="Please choose a valid date")
    if not bool(payload.get("shift", True)):
        end, src = session_end_for(db, subject=subject)
        return {"shifted": [], "overflow": False, "session_end": str(end), "deadline_for": src}
    return _plan_shift(db, tp, subject, nd, class_name=payload.get("class_name"),
                       batch_id=payload.get("batch_id"))


@router.post("/extra-class")
def create_extra_class(payload: dict, db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    """v86: Extra class request — KOI AUTO-SHIFT NAHI. Missed/absent class ki
       compensation teacher khud alag slot pe karta hai; baaki classes apni
       jagah rehti hain. Sab kuch admin approval par hi live hota hai."""
    from models import TimetableEntry, User, UserRole, Notification
    tp = get_teacher_profile(current_user, db)
    _ensure_v86(db)
    subject = (payload.get("subject") or "").strip()
    if subject not in (tp.subjects or []):
        raise HTTPException(status_code=400, detail="This is not your subject")
    try:
        nd = _dt2.strptime(payload["date"], "%Y-%m-%d").date()
    except Exception:
        raise HTTPException(status_code=400, detail="Please choose a valid date")
    time_text = clock_input(payload.get("time"), True, True)
    chapter = (payload.get("chapter") or payload.get("topic") or "Extra Class").strip()
    part = (payload.get("topic") or "").strip() or None

    # Same slot pe pehle se class hai to rok do — extra class alag timing pe hi honi chahiye
    def _tmin(s):
        m = _parse_hhmm(s)
        return m if m is not None else -1
    clash = None
    for x in db.query(TimetableEntry).filter(
            TimetableEntry.teacher_id == tp.id,
            TimetableEntry.entry_date == nd, TimetableEntry.archive_gen_id.is_(None),
            TimetableEntry.status == "approved").all():
        if time_text and _tmin(x.time_text) == _tmin(time_text) and _tmin(time_text) >= 0:
            clash = x
            break
    if clash:
        raise HTTPException(status_code=400,
            detail=f"Is date/time pe aapki {clash.subject} class already hai "
                   f"({clock_display(clash.time_text) or ''}). Extra class ke liye alag timing choose karein.")

    targets = (_et14_create_batches(db, tp, "extra", payload, [nd]) if "batch_selection" in payload
               else _tt_new_batches(payload))
    _guard_live_targets(db, tp, targets)
    if "batch_selection" in payload:
        duplicate = db.query(TimetableEntry.time_text).filter(TimetableEntry.teacher_id == tp.id,
            TimetableEntry.entry_date == nd, TimetableEntry.archive_gen_id.is_(None),
            TimetableEntry.status.in_(("approved", "pending"))).with_for_update().all()
        if _tmin(time_text) < 0 or any(_tmin(t) == _tmin(time_text) for t, in duplicate):
            raise HTTPException(409, "Check the time. Choose a free slot with no pending requests.")
    _made_ids = []
    for _tb in targets:
        e = TimetableEntry(
            teacher_id=tp.id, subject=subject,
            class_name=payload.get("class_name", "Class 12"),
            chapter=chapter, part=part, entry_date=nd, day=WEEK[nd.weekday()],
            time_text=time_text or None, entry_type="chapter", status="pending",
            batch_id=_tb,
        )
        db.add(e); db.flush()
        _made_ids.append(e.id)

    for adm in db.query(User).filter(User.role == UserRole.admin).all():
        msg = (f"{current_user.name} requested an extra class for {subject} "
               f"({nd} {time_text}). Other classes will not shift — this will be a separate slot.")
        db.add(Notification(user_id=adm.id, title="New Extra Class Request",
                            message=msg, notif_type="class_request"))
    db.commit()
    return {"id": (_made_ids[0] if _made_ids else None), "ids": _made_ids, "shift_count": 0,
            "batches": len(_made_ids),
            "message": "Request sent to the admin. Once approved, this extra class will be added at your chosen time — other classes stay as they are."}

# =====================================================================
# v86: CLASS MOVE HELPERS (leave auto-move / admin move) + TEACHER RESCHEDULE
# Sirf TEACHER ki khud ki request reschedule-count me jati hai —
# admin ya approved-leave ki wajah se hua move count/salary ko touch nahi karta.
# =====================================================================
def _tt_student_users(db, subject, batch_id, class_name):
    """Limit timetable alerts to active students of this subject, class and batch."""
    from models import StudentProfile as sp, StudentBatch as sb, User
    from sqlalchemy import or_
    q = db.query(sp.user_id, sp.subjects, sp.class_level, sp.class_name).join(
        User, sp.user_id == User.id).filter(User.is_active.is_(True), User.role == "student")
    if batch_id:
        q = q.filter(or_(sp.batch_id == batch_id,
                         sp.id.in_(db.query(sb.student_id).filter(sb.batch_id == batch_id))))
    grade = _cls_digits_t(class_name or "")
    for uid, subjects, level, cls in q:
        student_grade = _cls_digits_t(level or cls or "")
        if grade and student_grade and grade != student_grade:
            continue
        if any(_subj_eq(subject, s) for s in (subjects or [])):
            yield uid


def _notify_class_moved(db, tp, moved, headline, note):
    """moved = [(entry, old_date, old_time), ...] — students ko teacher ki PHOTO ke
    saath notification (image_url -> student photo endpoint)."""
    from models import Notification
    img = f"/api/student/teacher/{tp.id}/photo" if getattr(tp, "photo_b64", None) else None
    by_sub = {}
    for e, od, ot in moved:
        by_sub.setdefault((e.subject or "", e.batch_id, e.class_name), []).append((e, od, ot))
    for (subj, bid, grade), rows in by_sub.items():
        parts = []
        for e, od, ot in rows[:6]:
            cls = f" ({e.class_name})" if e.class_name else ""
            ods = od.strftime("%d %b") if od else "—"
            nds = e.entry_date.strftime("%d %b") if e.entry_date else "—"
            parts.append(f"{subj}{cls}: {ods} {clock_display(ot) or ''} → {nds} {clock_display(e.time_text) or ''}".replace("  ", " ").strip())
        if len(rows) > 6:
            parts.append(f"+{len(rows) - 6} more")
        msg = (note + " " if note else "") + "; ".join(parts) + ". Check your time table."
        for uid in _tt_student_users(db, subj, bid, grade):
            db.add(Notification(user_id=uid, title=f"{headline}{subj}",
                                message=msg, notif_type="class_rescheduled",
                                image_url=img))

def _auto_move_leave_classes(db, tp, lv):
    """Approved FULL leave ke dinon ki pending classes aage move karta hai —
    leave ke span ke barabar days aage; same-time collision pe aur aage (max 14).
    resched_by='leave' => teacher ke reschedule count/salary pe koi asar NAHI."""
    from models import TimetableEntry
    _ensure_v86(db)
    if (lv.leave_type or "full") != "full":
        return []
    span = max(1, (lv.end_date - lv.start_date).days + 1)
    rows = db.query(TimetableEntry).filter(
        TimetableEntry.teacher_id == tp.id,
        TimetableEntry.entry_date >= lv.start_date, TimetableEntry.archive_gen_id.is_(None),
        TimetableEntry.entry_date <= lv.end_date,
        TimetableEntry.status == "approved",
        TimetableEntry.completed == False).all()
    moved = []
    for e in rows:
        od, ot = e.entry_date, e.time_text
        nd = e.entry_date + timedelta(days=span)
        em = _parse_hhmm(e.time_text)
        for _try in range(14):
            conf = db.query(TimetableEntry).filter(
                TimetableEntry.teacher_id == tp.id,
                TimetableEntry.entry_date == nd, TimetableEntry.archive_gen_id.is_(None),
                TimetableEntry.id != e.id,
                TimetableEntry.status == "approved").all()
            if em is None or not any(_parse_hhmm(x.time_text) == em for x in conf):
                break
            nd += timedelta(days=1)
        e.entry_date = nd
        e.day = nd.strftime("%A")
        e.resched_by = "leave"
        moved.append((e, od, ot))
    return moved

@router.post("/tt-reschedule")
def request_tt_reschedule(payload: dict = Body(...), db: Session = Depends(get_db),
                          current_user=Depends(get_teacher)):
    """Topic-edit modal ka 'Reschedule' button — timetable entry ki nayi date/time
    request. Admin approval ke baad apply hoti hai aur TEACHER ke monthly
    reschedule count me jati hai."""
    from models import (TimetableEntry, RescheduleRequest, RescheduleStatus,
                        User, UserRole, Notification)
    from datetime import time as _time
    tp = get_teacher_profile(current_user, db)
    _ensure_v86(db)
    try:
        eid = int(payload.get("entry_id"))
    except Exception:
        raise HTTPException(status_code=400, detail="entry_id is required")
    selected = "batch_selection" in payload
    rows = (_et14_select(db, tp, eid, "reschedule", payload) if selected else
            [db.query(TimetableEntry).filter(TimetableEntry.id == eid).with_for_update().first()])
    e = rows[0]
    if not _can_delete_schedule(tp, e):
        raise HTTPException(status_code=404, detail="Entry not found")
    if e.completed:
        raise HTTPException(status_code=400, detail="Completed class reschedule nahi ho sakti")
    try:
        nd = _dt2.strptime((payload.get("new_date") or "").strip(), "%Y-%m-%d").date()
    except Exception:
        raise HTTPException(status_code=400, detail="Please choose a valid new date")
    nt_txt = clock_input(payload.get("new_time"))
    mins = _parse_hhmm(nt_txt)
    if not nt_txt or mins is None or mins < 0 or mins >= 1440:
        raise HTTPException(status_code=400, detail="Please enter a valid new time (e.g. 5:00 PM)")
    reason = (payload.get("reason") or "").strip()
    if not reason:
        raise HTTPException(status_code=400, detail="Please write a short reason")
    before = len(rows)
    is_test = _tt_is_test_entry(e)
    if is_test:
        if e.linked_test_id or e.mirror_of_id or (not selected and not _tt_running(db, rows)):
            raise HTTPException(409, "This test slot is no longer available.")
        # One batch may already have the intended time. Avoid a duplicate
        # approval, notification and monthly reschedule charge for that row.
        rows = [r for r in rows if r.entry_date != nd or _parse_hhmm(r.time_text) != mins]
    if selected or is_test:
        _et14_date_guard(db, [r.batch_id for r in rows], [nd])
        if rows:
            _et14_schedule_conflicts(db, tp, rows, nt_txt, nd)
    # Fresh locking read after acquiring all selected slot locks.
    pending = db.query(RescheduleRequest).filter(
        RescheduleRequest.tt_entry_id.in_([r.id for r in rows]),
        RescheduleRequest.status == RescheduleStatus.pending).order_by(RescheduleRequest.id).with_for_update().all()
    for req in pending:
        if (is_test and req.teacher_id == tp.id and req.new_date == nd
                and req.new_time == _time(*divmod(mins, 60))):
            continue
        target = next(r for r in rows if r.id == req.tt_entry_id)
        label = f"Batch #{target.batch_id}" if target.batch_id else "This class"
        raise HTTPException(409 if selected else 400,
                            f"{label} already has a pending reschedule request. Review the batches.")
    already = {req.tt_entry_id for req in pending}
    rows = [r for r in rows if r.id not in already]
    if not rows:
        return {"requested": 0, "unchanged": before,
                "message": "The selected times already match or are awaiting approval. No new request was needed."}
    batches = _et14_batch_rows(db, {r.batch_id for r in rows if r.batch_id}) if selected else {}
    for row in rows:
        om = _parse_hhmm(row.time_text)
        b = batches.get(row.batch_id)
        # The existing admin approval page displays the request reason, but has
        # no batch column. Include the exact session to distinguish same-name rows.
        label = " · ".join(filter(None, (b.name, b.session, f"#{b.id}"))) if b else ""
        db.add(RescheduleRequest(
            class_entry_id=None, tt_entry_id=row.id, teacher_id=tp.id,
            original_date=row.entry_date,
            original_time=(_time(*divmod(om, 60)) if om is not None and 0 <= om < 1440 else None),
            new_date=nd, new_time=_time(*divmod(mins, 60)), reason=f"{label} — {reason}" if label else reason,
            status=RescheduleStatus.pending))
    count = len(rows)
    for adm in db.query(User).filter(User.role == UserRole.admin).all():
        db.add(Notification(
            user_id=adm.id, title="Reschedule Request",
            message=(f"{current_user.name} wants to move {e.subject} ({count} selected) "
                     f"of {e.entry_date} to {nd} {nt_txt}. Reason: {reason}"),
            notif_type="reschedule_request"))
    db.commit()
    return {"requested": count, "unchanged": before - count, "message": (f"{count} requests sent. Each class will move after admin approval "
            "and each approved request counts toward your monthly reschedules." if count > 1 else
            "Request sent to the admin. The class will move after approval, and this will count toward your monthly reschedule count.")}

# =====================================================================
# TEACHER ATTENDANCE (PUNCH IN / PUNCH OUT) + CONTRACT + PAYOUT
# =====================================================================
def _ist_now():
    """Railway server UTC pe chalta hai — IST me convert karke store/show karte hain."""
    return datetime.utcnow() + timedelta(hours=5, minutes=30)

def _fmt_t(dt):
    return dt.strftime("%I:%M %p") if dt else None

def _att_hours(a):
    if a and a.punch_in and a.punch_out:
        return round((a.punch_out - a.punch_in).total_seconds() / 3600, 1)
    return None

# Present tabhi count hoga jab punch-in aur punch-out ke beech kam se kam itne ghante hon.
MIN_PRESENT_HOURS = 1.0

def _is_present(a):
    """Present = punch-in + punch-out dono, aur gap >= MIN_PRESENT_HOURS."""
    if not a or not a.punch_in or not a.punch_out:
        return False
    return (a.punch_out - a.punch_in).total_seconds() >= MIN_PRESENT_HOURS * 3600

def _is_short(a):
    """Short day = punch complete but gap < MIN_PRESENT_HOURS (present nahi, absent bhi nahi)."""
    if not a or not a.punch_in or not a.punch_out:
        return False
    return (a.punch_out - a.punch_in).total_seconds() < MIN_PRESENT_HOURS * 3600

def _leave_days_map(db, teacher_id, start, end, unpaid_only=False):
    """Approved leaves -> {date: 1.0|0.5} month range ke andar.
    v86: unpaid_only=True -> sirf UNPAID leaves (salary deduction ke liye);
    paid leaves attendance me 'Leave' dikhti hain par pay se kati nahi."""
    from models import TeacherLeave
    out = {}
    q = db.query(TeacherLeave).filter(
        TeacherLeave.teacher_id == teacher_id,
        TeacherLeave.status == "approved",
        TeacherLeave.start_date < end, TeacherLeave.end_date >= start)
    for lv in q.all():
        if unpaid_only and bool(getattr(lv, "paid", False)):
            continue
        d = max(lv.start_date, start)
        e = min(lv.end_date, end - timedelta(days=1))
        val = 0.5 if lv.leave_type == "half" else 1.0
        while d <= e:
            out[d] = val
            d += timedelta(days=1)
    return out

def _elapsed_days(start, end):
    """Month range me aaj tak kitne din guzar chuke (future month = 0)."""
    today = _ist_now().date()
    if today < start:
        return 0
    last = min(today, end - timedelta(days=1))
    return (last - start).days + 1

def _month_range(month: str):
    """'2026-07' -> (date(2026,7,1), date(2026,8,1)). Galat format pe current month."""
    try:
        y, m = month.split("-"); y = int(y); m = int(m)
        assert 1 <= m <= 12
    except Exception:
        n = _ist_now(); y, m = n.year, n.month
    start = date(y, m, 1)
    end = date(y + 1, 1, 1) if m == 12 else date(y, m + 1, 1)
    return start, end

# =============================================
# SMART WORK POLICY (per-teacher timing — admin set karta hai)
# =============================================
WORK_TYPES = ("full_time", "part_time")
POLICY_MODES = ("fixed", "hours", "flexible")
DEFAULT_REQUIRED_HOURS = 8.0
MAX_WORK_HOURS = 16.0

def _default_policy(teacher_id=None):
    return {"teacher_id": teacher_id, "configured": False,
            "work_type": "full_time", "mode": "hours",
            "required_hours": DEFAULT_REQUIRED_HOURS,
            "entry_time": "", "exit_time": "", "break_minutes": 0,
            "disabled": False}

def _parse_hhmm24(s):
    """'09:30' (24h policy time) -> minutes since midnight. Invalid -> None.
    NOTE: naam alag rakha hai — 2487 wala flexible _parse_hhmm (am/pm samajhta hai)
    _delay_of/_duration_of ke liye chahiye; yeh usko shadow nahi karna chahiye."""
    try:
        h, m = str(s or "").strip().split(":")
        h, m = int(h), int(m)
        if 0 <= h <= 23 and 0 <= m <= 59:
            return h * 60 + m
    except Exception:
        pass
    return None

def _policy_from_row(p, teacher_id):
    """Saved row + defaults merge -> normalized policy dict."""
    d = _default_policy(teacher_id)
    if p:
        d.update({"configured": True,
                  "work_type": p.work_type if p.work_type in WORK_TYPES else "full_time",
                  "mode": p.mode if p.mode in POLICY_MODES else "hours",
                  "required_hours": float(p.required_hours or DEFAULT_REQUIRED_HOURS),
                  "entry_time": p.entry_time or "", "exit_time": p.exit_time or "",
                  "break_minutes": int(p.break_minutes or 0),
                  "disabled": bool(getattr(p, "disabled", False))})
    if d["work_type"] != "full_time":
        d["break_minutes"] = 0          # lunch break sirf full-time me count hota hai
    return d

def _policy_dict(db, teacher_id):
    """Teacher ki saved policy + defaults merge. Punch/reports/payout sab yahi use karte hain."""
    from models import TeacherWorkPolicy
    p = db.query(TeacherWorkPolicy).filter(TeacherWorkPolicy.teacher_id == teacher_id).first()
    return _policy_from_row(p, teacher_id)

def _policy_map(db, teacher_ids):
    """Bulk: {teacher_id: policy dict} — admin reports me N+1 queries se bachne ke liye."""
    from models import TeacherWorkPolicy
    rows = db.query(TeacherWorkPolicy).filter(TeacherWorkPolicy.teacher_id.in_(teacher_ids or [0])).all()
    by_id = {r.teacher_id: r for r in rows}
    return {tid: _policy_from_row(by_id.get(tid), tid) for tid in (teacher_ids or [])}

def _policy_required(pol):
    """Ek din ke required NET hours.
    flexible = sirf minimum 1h; fixed = entry-exit span - break; hours = saved value."""
    if pol.get("mode") == "flexible":
        return MIN_PRESENT_HOURS
    if pol.get("mode") == "fixed":
        en, ex = _parse_hhmm24(pol.get("entry_time")), _parse_hhmm24(pol.get("exit_time"))
        if en is not None and ex is not None and ex > en:
            span = (ex - en) / 60.0 - (pol.get("break_minutes") or 0) / 60.0
            return max(MIN_PRESENT_HOURS, round(span, 2))
    return max(MIN_PRESENT_HOURS, float(pol.get("required_hours") or DEFAULT_REQUIRED_HOURS))

def _net_hours(a, pol):
    """Punch gap - lunch break (sirf full_time) = counted working hours."""
    gross = _att_hours(a)
    if gross is None:
        return None
    brk = (pol.get("break_minutes") or 0) / 60.0 if pol.get("work_type") == "full_time" else 0.0
    return round(max(0.0, gross - brk), 2)

def _day_status(a, pol):
    """Policy-aware day status: working | present | short | none.
    short = punch complete par required hours se kam => 'Present (Short)' count hota hai."""
    if not a or not a.punch_in:
        return "none"
    if not a.punch_out:
        return "working"
    net = _net_hours(a, pol)
    return "present" if (net or 0) >= _policy_required(pol) else "short"

def _extra_hours(a, pol):
    """Required se zyada net hours — SIRF display ke liye, extra payout NAHI."""
    if pol.get("mode") == "flexible":
        return 0.0                       # flexible me assigned hours hi nahi — extra concept nahi
    net = _net_hours(a, pol)
    if net is None:
        return 0.0
    return round(max(0.0, net - _policy_required(pol)), 2)

def _policy_label(pol):
    """UI chip text, e.g. 'Full Time · 8h/day' / 'Part Time · 09:30-18:30'."""
    wt = "Full Time" if pol.get("work_type") == "full_time" else "Part Time"
    mode = pol.get("mode")
    if mode == "flexible":
        return wt + " · Flexible (min 1h)"
    if mode == "fixed" and pol.get("entry_time") and pol.get("exit_time"):
        return "%s · %s-%s" % (wt, pol["entry_time"], pol["exit_time"])
    return "%s · %sh/day" % (wt, _policy_required(pol))

# =====================================================================
# PERFORMANCE PAYOUT ENGINE (monthly task-based, 1 Aug 2026 se effective)
# =====================================================================
PAYOUT_PERF_START = "2026-08"   # is month se performance system apply hota hai

# default template: (key, label, source, weight%, target) - total weight 100
PERF_DEFAULT_TEMPLATE = [
    ("live_class", "Live Classes",            "auto",   40, 0),   # target auto = timetable count
    ("dpp",        "DPP (1 per chapter)",     "auto",   15, 0),   # target auto = us month padhe gaye chapters
    ("test",       "Weekly Tests",            "auto",   15, 4),
    ("doubt",      "Doubt Resolution",        "auto",   5,  8),
    ("content",    "Notes / Free Content",    "auto",   5,  4),
    ("oneshot",    "One Shot Videos",         "manual", 8,  8),
    ("rapid",      "Rapid Revision Videos",   "manual", 4,  4),
    ("ytlive",     "YouTube Live Sessions",   "manual", 4,  4),
    ("shorts",     "Shorts",                  "manual", 4,  8),
]

_PAYOUT_TABLES_READY = False
def _ensure_payout_tables(db):
    """payout_templates / payout_tasks / payout_months tables pehli use me bana do
    (server pe Base.metadata.create_all na ho to bhi upgrade ho jaye). MySQL/Postgres
    dono dialects handle; har statement best-effort."""
    global _PAYOUT_TABLES_READY
    if _PAYOUT_TABLES_READY:
        return
    from sqlalchemy import text as _text
    stmts = [
        """CREATE TABLE IF NOT EXISTS payout_templates (
             id INTEGER PRIMARY KEY, teacher_id INTEGER, key VARCHAR(30),
             label VARCHAR(80), target INTEGER DEFAULT 0,
             weight_pct FLOAT DEFAULT 0, source VARCHAR(10) DEFAULT 'manual',
             sort INTEGER DEFAULT 0)""",
        "CREATE INDEX IF NOT EXISTS ix_payout_templates_teacher ON payout_templates (teacher_id)",
        """CREATE TABLE IF NOT EXISTS payout_tasks (
             id INTEGER PRIMARY KEY, teacher_id INTEGER, month VARCHAR(7),
             key VARCHAR(30), title VARCHAR(200), status VARCHAR(20) DEFAULT 'pending',
             ref_id INTEGER, done_date DATE, note VARCHAR(300),
             approved_by VARCHAR(120), approved_at DATETIME, created_at DATETIME)""",
        "CREATE INDEX IF NOT EXISTS ix_payout_tasks_teacher ON payout_tasks (teacher_id)",
        "CREATE INDEX IF NOT EXISTS ix_payout_tasks_month ON payout_tasks (month)",
        """CREATE TABLE IF NOT EXISTS payout_months (
             id INTEGER PRIMARY KEY, teacher_id INTEGER, month VARCHAR(7),
             status VARCHAR(20) DEFAULT 'finalized', snapshot TEXT,
             finalized_at DATETIME, paid_at DATETIME, created_at DATETIME)""",
        "CREATE INDEX IF NOT EXISTS ix_payout_months_teacher ON payout_months (teacher_id)",
    ]
    for st in stmts:
        try:
            db.execute(_text(st))
            db.commit()
        except Exception:
            db.rollback()
    _PAYOUT_TABLES_READY = True

def _chapter_key(name):
    """Chapter naam ko compare-able key me badalta hai: 'Chapter 3: Motion' -> 'n3',
    'Lesson 3 - X (Part 2)' -> 'n3'. Parts ignore hote hain (kisi bhi part ka DPP chalega).
    Number na mile to normalized string."""
    import re as _re
    s2 = _re.sub(r"\bpart\s*\d+\b", "", (name or "").lower())
    m = _re.search(r"(?:chapter|lesson|ch\.?|path|paath)\s*[-\u2013:.]?\s*(\d+)", s2)
    if m:
        return "n" + m.group(1)
    m2 = _re.search(r"(\d+)", s2)
    if m2:
        return "n" + m2.group(1)
    return _re.sub(r"[^a-z0-9\u0900-\u097F]+", " ", s2).strip()[:40]

def _is_grammar_entry(name):
    """Grammar/writing entries ke liye DPP compulsory nahi (book chapters ke liye hi)."""
    import re as _re
    return bool(_re.search(r"grammar|tense|narration|direct|indirect|voice|clause|modal|preposition|conjunction|writing|essay|letter|notice|punctuation|comprehension", (name or ""), _re.I))

def _perf_seed(db, tp_id):
    """Teacher ka template nahi hai to default bana do (idempotent)."""
    from models import PayoutTemplate
    _ensure_payout_tables(db)
    if db.query(PayoutTemplate).filter(PayoutTemplate.teacher_id == tp_id).count():
        return
    for i, (k, lbl, src, w, tg) in enumerate(PERF_DEFAULT_TEMPLATE):
        db.add(PayoutTemplate(teacher_id=tp_id, key=k, label=lbl, source=src,
                              weight_pct=w, target=tg, sort=i))
    db.commit()

def compute_performance(db, teacher_id: int, month: str):
    """Month ka performance calculation - policy ke 5 rules ke saath:
    1. sab kuch same month me complete -> 100% payout
    2. same month me postpone karke complete -> completed (no deduction)
    3. next month me complete -> previous month ke liye count NAHI (delayed)
    4. delayed sirf record ke liye; next month ka assigned ho tabhi wahan count
    5. assigned/completed/pending/delayed/completion%/payout% sab auto.
    Category weight% ke hisaab se proportional deduction."""
    from models import (PayoutTemplate, PayoutTask, PayoutMonth, TimetableEntry,
                        DPP, Doubt, Material)
    start, end = _month_range(month)
    mk = start.strftime("%Y-%m")
    today = _ist_now().date()
    period_end = min(today, end - timedelta(days=1))
    is_current = (start.year == today.year and start.month == today.month)
    started = mk >= PAYOUT_PERF_START

    _perf_seed(db, teacher_id)
    tpl = db.query(PayoutTemplate).filter(
        PayoutTemplate.teacher_id == teacher_id).order_by(PayoutTemplate.sort, PayoutTemplate.id).all()

    tasks = db.query(PayoutTask).filter(
        PayoutTask.teacher_id == teacher_id, PayoutTask.month == mk).all()
    def _task_out(t):
        delayed = bool(t.done_date and not (start <= t.done_date < end))
        return {"id": t.id, "key": t.key, "title": t.title, "status": t.status,
                "done_date": str(t.done_date) if t.done_date else None,
                "note": t.note or "", "delayed": delayed,
                "approved_by": t.approved_by, "ref_id": t.ref_id,
                "created_at": t.created_at.strftime("%d %b") if t.created_at else ""}

    cats = []
    for t in tpl:
        target = t.target or 0
        done = pending = delayed = 0
        missing = []
        if not started:
            cats.append({"key": t.key, "label": t.label, "source": t.source,
                         "target": 0, "done": 0, "pending": 0, "delayed": 0,
                         "weight": t.weight_pct, "completion": 0})
            continue
        if t.key == "live_class":
            entries = db.query(TimetableEntry).filter(
                TimetableEntry.teacher_id == teacher_id,
                TimetableEntry.entry_date >= start, TimetableEntry.entry_date < end,
                TimetableEntry.entry_type == "chapter",
                TimetableEntry.status == "approved").all()
            missed = {x.ref_id for x in tasks if x.key == "live_class" and x.status == "missed"}
            target = len(entries)
            due = [e for e in entries if e.entry_date and e.entry_date <= period_end and e.id not in missed]
            done = len(due)
            pending = max(0, target - done)
        elif t.source == "auto":
            if t.key == "dpp":
                # RULE: 1 chapter = 1 DPP compulsory. Chapter ke 4 parts ho to kisi
                # bhi 1 part me DPP aa jaye -> chapter complete (baaki parts optional).
                # Kisi bhi part me DPP nahi -> wo chapter miss -> proportional deduction.
                entries = db.query(TimetableEntry).filter(
                    TimetableEntry.teacher_id == teacher_id,
                    TimetableEntry.entry_date >= start, TimetableEntry.entry_date < end,
                    TimetableEntry.entry_type == "chapter",
                    TimetableEntry.status == "approved").all()
                chapters = {}
                for e in entries:
                    if _is_grammar_entry(e.chapter):
                        continue
                    chapters.setdefault(((e.subject or "").strip().lower(), _chapter_key(e.chapter)),
                                        (e.chapter or "").strip())
                target = len(chapters)
                dpps = db.query(DPP).filter(
                    DPP.teacher_id == teacher_id, DPP.is_active == True,
                    DPP.created_at >= start, DPP.created_at < end).all()
                have = {((d.subject or "").strip().lower(), _chapter_key(d.reference)) for d in dpps}
                missing = [nm for k, nm in chapters.items() if k not in have]
                done = target - len(missing)
            elif t.key == "test":
                from models import Exam
                done = db.query(Exam).filter(Exam.teacher_id == teacher_id,
                        Exam.created_at >= start, Exam.created_at < end).count()
            elif t.key == "doubt":
                done = db.query(Doubt).filter(Doubt.teacher_id == teacher_id,
                        Doubt.resolved_at >= start, Doubt.resolved_at < end).count()
            elif t.key == "content":
                done = db.query(Material).options(defer(Material.content_b64)).filter(Material.teacher_id == teacher_id,
                        Material.created_at >= start, Material.created_at < end).count()
            pending = max(0, target - done) if target else 0
        else:  # manual - approved + done_date is month me ho tabhi count (rule 2/3)
            mine = [x for x in tasks if x.key == t.key and x.status == "approved"]
            in_month = [x for x in mine if x.done_date and start <= x.done_date < end]
            delayed = len([x for x in mine if x.done_date and not (start <= x.done_date < end)])
            done = len(in_month)
            pending = max(0, target - done) if target else 0
        completion = (min(done, target) / target) if target else 0
        row = {"key": t.key, "label": t.label, "source": t.source,
               "target": target, "done": done, "pending": pending,
               "delayed": delayed, "weight": t.weight_pct,
               "completion": round(completion, 4)}
        if t.key == "dpp" and started:
            row["missing"] = sorted(missing)
        cats.append(row)

    # weight renormalize: jin categories ka target 0 hai wo calculation se baahar
    active = [c for c in cats if c["target"] > 0]
    wsum = sum(c["weight"] for c in active) or 1
    perf_pct = sum(c["weight"] * c["completion"] for c in active) / wsum
    totals = {
        "target": sum(c["target"] for c in active),
        "done": sum(min(c["done"], c["target"]) for c in active),
        "pending": sum(c["pending"] for c in active),
        "delayed": sum(c["delayed"] for c in active),
        "completion_pct": round(perf_pct * 100, 1),
    }
    fin = db.query(PayoutMonth).filter(
        PayoutMonth.teacher_id == teacher_id, PayoutMonth.month == mk).first()
    return {
        "month": mk, "started": started, "is_current_month": is_current,
        "perf_start": PAYOUT_PERF_START,
        "perf_ratio": round(perf_pct, 6),
        "categories": cats, "totals": totals,
        "perf_pct": round(perf_pct * 100, 1),
        "tasks": [_task_out(x) for x in sorted(tasks, key=lambda z: (z.key, z.id))],
        "awaiting_approval": len([x for x in tasks if x.status == "pending"]),
        "finalized": bool(fin), "paid": bool(fin and fin.status == "paid"),
        "finalized_at": fin.finalized_at.strftime("%d %b %Y") if fin and fin.finalized_at else None,
    }

def compute_payout(db, teacher_id: int, month: str):
    """Transparent payout breakdown — teacher aur admin dono yahi dekhte hain.
    Net = Base + Allowances + Extras + Bonus - Manual Deductions - Attendance Deduction.
    Attendance Deduction = (absent + UNPAID approved leave) x per-day rate.
    v86: admin leave approve karte waqt PAID/UNPAID choose karta hai — PAID leave pe
    koi deduction nahi; UNPAID leave (default) per-day rate se katti hai.
    Bina approval ki chhutti (absent) ka penalty rule baad me add hoga."""
    from models import TeacherContract, TeacherAttendance, PayoutAdjustment
    _ensure_geofence(db); _ensure_v86(db)
    c = db.query(TeacherContract).filter(TeacherContract.teacher_id == teacher_id).first()
    if not c:
        return None
    start, end = _month_range(month)
    month_key = start.strftime("%Y-%m")
    att_rows = db.query(TeacherAttendance).filter(
        TeacherAttendance.teacher_id == teacher_id,
        TeacherAttendance.att_date >= start, TeacherAttendance.att_date < end).all()
    # Smart policy: short day (required hours se kam) bhi PRESENT/paid hai — deduction nahi.
    # Isliye present + short ka total pehle jaisa hi rehta hai => payout figure bilkul same.
    pol = _policy_dict(db, teacher_id)
    full_days = sum(1 for a in att_rows if _day_status(a, pol) == "present")
    short = sum(1 for a in att_rows if _day_status(a, pol) == "short")
    present = full_days + short
    extra_hours = round(sum(_extra_hours(a, pol) for a in att_rows), 1)
    leave_days = sum(_leave_days_map(db, teacher_id, start, end).values())
    unpaid_leave = sum(_leave_days_map(db, teacher_id, start, end, unpaid_only=True).values())
    paid_leave = round(leave_days - unpaid_leave, 1)
    wd = c.working_days or 26
    base = c.base_salary or 0
    per_day = round(base / wd) if wd else 0
    # Approved UNPAID leave = per-day rate ki deduction (penalty nahi);
    # PAID leave = deduction NAHI; short day (assigned hours se kam) PRESENT hai;
    # bina approval ki chhutti (absent) = deduction
    # (absent par alag PENALTY rule baad me add hoga).
    absent = max(0, round(wd - present - leave_days))
    leave_ded = round(per_day * unpaid_leave)
    att_deduction = per_day * absent + leave_ded
    adjs = db.query(PayoutAdjustment).filter(
        PayoutAdjustment.teacher_id == teacher_id,
        PayoutAdjustment.month == month_key).order_by(PayoutAdjustment.created_at).all()
    extras = sum(a.amount or 0 for a in adjs if a.kind == "extra")
    bonus = sum(a.amount or 0 for a in adjs if a.kind == "bonus")
    manual_ded = sum(a.amount or 0 for a in adjs if a.kind == "deduction")
    perf = compute_performance(db, teacher_id, month)
    gross = base + (c.allowances or 0)
    perf_pct = (perf.get("perf_ratio", perf["perf_pct"] / 100.0)) if (perf and perf["started"]) else 1.0
    perf_pay = round(gross * perf_pct)
    perf_ded = gross - perf_pay
    net = perf_pay + extras + bonus - manual_ded - att_deduction
    now = _ist_now()
    return {
        "month": month_key,
        "is_current_month": (start.year == now.year and start.month == now.month),
        "base_salary": base, "allowances": c.allowances or 0,
        "working_days": wd, "present_days": present, "absent_days": absent,
        "short_days": short, "full_days": full_days, "leave_days": leave_days,
        "paid_leave_days": paid_leave, "unpaid_leave_days": unpaid_leave,
        "extra_hours": extra_hours,
        "min_hours": MIN_PRESENT_HOURS, "required_hours": _policy_required(pol),
        "per_day_rate": per_day, "attendance_deduction": att_deduction,
        "leave_deduction": leave_ded, "unpaid_days": absent + unpaid_leave,
        "extras": extras, "bonus": bonus, "manual_deductions": manual_ded,
        "gross_salary": gross, "performance": perf,
        "perf_pct": perf["perf_pct"] if perf["started"] else None,
        "perf_pay": perf_pay, "perf_deduction": perf_ded,
        "net_payout": net,
        "rules": [r.strip() for r in (c.rules_text or "").splitlines() if r.strip()],
        "adjustments": [{"id": a.id, "kind": a.kind, "amount": a.amount, "note": a.note or ""} for a in adjs],
        "designation": c.designation, "accepted": bool(c.accepted)
    }

# =====================================================================
# EARNINGS-BASED PAYOUT (v80) — appointment-letter model
# pay structure: retainer (60% of max) + quality + notes/DPP + doubts + project
# =====================================================================
EARNINGS_DEFAULTS = {
    "class_retainer": 15000, "class_quality": 1000, "notes_dpp": 2000,
    "doubt_resolution": 1000, "project_delivery": 6000,
    "tests_target": 4, "videos_target": 8, "live_target": 4, "shorts_target": 8,
    "payout_mode": "standard", "contract_base": 0, "task_rate": 0, "project_rate": 0,
    "delay_relax": 0, "delay_deduct": 0, "reject_relax": 0, "reject_deduct": 0,
    "working_days": 26, "contract_notes": "",
}
# Contract/task-based payout config fields (admin-editable)
CONTRACT_NUM_FIELDS = ("contract_base", "task_rate", "project_rate", "working_days",
                       "delay_relax", "delay_deduct", "reject_relax", "reject_deduct")
EARNINGS_PAY_FIELDS = ("class_retainer", "class_quality", "notes_dpp",
                       "doubt_resolution", "project_delivery")
EARNINGS_TARGET_FIELDS = ("tests_target", "videos_target", "live_target", "shorts_target")


def _jr(x):
    """JS Math.round ke barabar (half-up) — Python round() banker's rounding karta hai."""
    import math as _m
    return int(_m.floor(float(x) + 0.5))


def get_pay_config(db, teacher_id):
    """Saved config ho to wo, warna defaults ke saath transient (unsaved) row."""
    from models import TeacherPayConfig
    cfg = db.query(TeacherPayConfig).filter(TeacherPayConfig.teacher_id == teacher_id).first()
    if cfg:
        return cfg
    return TeacherPayConfig(teacher_id=teacher_id, **EARNINGS_DEFAULTS)


def calc_earnings(a, pay):
    """Appointment-letter earnings rule ka exact port.
    a = month activity dict, pay = 5 amounts + 4 targets.
    STRICT (v82): koi free credit nahi — jis component ki activity/denominator
    0 hai uska amount bhi 0. Sirf actual recorded activity se earning banti hai."""
    max_potential = sum(int(pay[k]) for k in EARNINGS_PAY_FIELDS)
    if not any([a["classes_scheduled"], a["classes_conducted"], a["notes_uploaded"],
                a["dpp_uploaded"], a["tests_created"], a["videos_made"], a["live_sessions"],
                a["shorts_made"], a["doubts_assigned"], a["doubts_resolved"],
                a["tasks_assigned"], a["tasks_on_time"]]):
        return {
            "class_earned": 0, "class_quality_earned": 0, "notes_earned": 0,
            "dpp_earned": 0, "tests_earned": 0, "doubt_earned": 0, "task_earned": 0,
            "gross_earned": 0, "max_potential": max_potential, "perf_score": 0,
            "tds": 0, "other_deduct": 0, "net_payable": 0,
            "pcts": {"class": 0, "quality": 0, "notes": 0, "dpp": 0, "tests": 0,
                     "doubt": 0, "task": 0, "content": 0},
        }
    sched = a["classes_scheduled"]
    cond = a["classes_conducted"]

    def _cap(x, t):
        # v82: target 0 hai aur actual bhi 0 -> 0 (free full credit nahi);
        # target 0 par actual > 0 -> full credit (target exceed kar diya)
        if t > 0:
            return min(x / t, 1)
        return 1 if x > 0 else 0

    class_pct = min(cond / sched, 1) if sched > 0 else 0
    class_earned = _jr(pay["class_retainer"] * class_pct)

    # Figma parity: late scheduled ke against measure hota hai (1 late of 20 -> 950),
    # lekin v82: ek bhi class conduct nahi hui to quality bhi 0 (free credit nahi)
    quality_pct = (max(0, 1 - a["late_classes"] / sched)
                   if (sched > 0 and cond > 0) else 0)
    class_quality_earned = _jr(pay["class_quality"] * quality_pct)

    notes_pct = min(a["notes_uploaded"] / cond, 1) if cond > 0 else 0
    # v83: DPP pct chapter-coverage se (1 chapter = 1 DPP). Purane payloads me
    # dpp_covered nahi hai to raw upload count par fallback. (v-fix: 1 par cap)
    dpp_pct = min(a.get("dpp_covered", a["dpp_uploaded"]) / cond, 1) if cond > 0 else 0
    test_pct = _cap(a["tests_created"], pay["tests_target"])
    notes_earned = _jr(pay["notes_dpp"] * 0.40 * notes_pct)
    dpp_earned = _jr(pay["notes_dpp"] * 0.40 * dpp_pct)
    tests_earned = _jr(pay["notes_dpp"] * 0.20 * test_pct)

    doubt_pct = min(a["doubts_resolved"] / a["doubts_assigned"], 1) if a["doubts_assigned"] > 0 else 0
    doubt_earned = _jr(pay["doubt_resolution"] * doubt_pct)

    task_pct = min(a["tasks_on_time"] / a["tasks_assigned"], 1) if a["tasks_assigned"] > 0 else 0
    content_pct = (_cap(a["tests_created"], pay["tests_target"]) * 0.25 +
                   _cap(a["videos_made"], pay["videos_target"]) * 0.40 +
                   _cap(a["live_sessions"], pay["live_target"]) * 0.24 +
                   _cap(a["shorts_made"], pay["shorts_target"]) * 0.11)
    task_earned = _jr(pay["project_delivery"] * (task_pct * 0.5 + content_pct * 0.5))

    gross = (class_earned + class_quality_earned + notes_earned + dpp_earned +
             tests_earned + doubt_earned + task_earned)
    max_potential = sum(int(pay[k]) for k in EARNINGS_PAY_FIELDS)
    perf = _jr(gross / max_potential * 100) if max_potential else 0
    return {
        "class_earned": class_earned, "class_quality_earned": class_quality_earned,
        "notes_earned": notes_earned, "dpp_earned": dpp_earned, "tests_earned": tests_earned,
        "doubt_earned": doubt_earned, "task_earned": task_earned,
        "gross_earned": gross, "max_potential": max_potential, "perf_score": perf,
        "tds": 0, "other_deduct": 0, "net_payable": gross,
        "pcts": {"class": round(class_pct, 4), "quality": round(quality_pct, 4),
                 "notes": round(notes_pct, 4), "dpp": round(dpp_pct, 4), "tests": round(test_pct, 4),
                 "doubt": round(doubt_pct, 4), "task": round(task_pct, 4),
                 "content": round(content_pct, 4)},
    }


def _month_activity(db, tp, month):
    """Portal activity logs se us month ke salary-input stats."""
    from models import (TimetableEntry, Material, Test, DPP, Doubt, VideoTask,
                        RescheduleRequest, RescheduleStatus, Exam, DppPack)
    y, m = int(month[:4]), int(month[5:7])
    start = date(y, m, 1)
    end = date(y + 1, 1, 1) if m == 12 else date(y, m + 1, 1)
    dt0, dt1 = datetime.combine(start, datetime.min.time()), datetime.combine(end, datetime.min.time())

    # The timetable is SUBJECT-based: the teacher's own class list matches entries by
    # TimetableEntry.subject IN tp.subjects (not teacher_id). So count the same way here,
    # otherwise classes the teacher actually sees + completes never show up.
    _subs = tp.subjects or []
    _base = db.query(TimetableEntry).filter(TimetableEntry.entry_type == "chapter")
    if _subs:
        _base = _base.filter(TimetableEntry.subject.in_(_subs))
    else:
        _base = _base.filter(TimetableEntry.teacher_id == tp.id)
    all_ce = [e for e in _base.all()
              if (e.status or "approved") not in ("rejected", "cancelled", "declined", "deleted", "pending")]

    def _held_this_month(e):
        if getattr(e, "completed_at", None):
            return dt0 <= e.completed_at < dt1
        return bool(e.entry_date and start <= e.entry_date < end)

    done = [e for e in all_ce if e.completed and _held_this_month(e)]
    conducted = len(done)
    dated = [e for e in all_ce if e.entry_date and start <= e.entry_date < end]
    scheduled = max(len(dated), conducted)
    late = sum(1 for e in done if _delay_band(_delay_of(e)) == "late")

    mats = db.query(Material).options(defer(Material.content_b64)).filter(
        Material.teacher_id == tp.id,
        Material.created_at >= dt0, Material.created_at < dt1).all()
    notes = sum(1 for x in mats if (x.material_type or "") == "notes")
    mat_dpp = sum(1 for x in mats if (x.material_type or "") == "dpp")
    mat_test = sum(1 for x in mats if (x.material_type or "") == "test")
    dpps = db.query(DPP).filter(
        DPP.teacher_id == tp.id, DPP.created_at >= dt0, DPP.created_at < dt1).count()
    tests = db.query(Test).filter(
        Test.teacher_id == tp.id, Test.created_at >= dt0, Test.created_at < dt1).count()
    # Real teacher flow: "Create Test" saves an Exam, and DPPs are saved as DppPacks.
    # Count those too (the legacy Test/DPP tables are mostly empty now).
    try:
        exams = db.query(Exam).filter(
            Exam.teacher_id == tp.id, Exam.is_active.isnot(False),
            Exam.created_at >= dt0, Exam.created_at < dt1).count()
    except Exception:
        exams = 0
    try:
        dpp_packs = db.query(DppPack).filter(
            DppPack.teacher_id == tp.id,
            DppPack.created_at >= dt0, DppPack.created_at < dt1).count()
    except Exception:
        dpp_packs = 0

    # Videos this month — collab-aware (primary teacher OR a collaborator). Count a video
    # if it was SUBMITTED or PUBLISHED (has a youtube_url) with an effective date in the
    # month, so directly-published / collab videos that lack a submitted_at still count.
    # Projects (one-shot/rapid-revision) are tracked separately.
    from sqlalchemy import or_ as _orV
    try:
        from video_tasks import _collab_all_ids as _caiV
    except Exception:
        _caiV = None
    _vcand = db.query(VideoTask).filter(
        _orV(VideoTask.teacher_id == tp.id,
             VideoTask.collab_teacher_ids.like("%" + str(tp.id) + "%")),
        VideoTask.status != "rejected").all()
    videos = live = shorts = 0
    for t in _vcand:
        try:
            if t.teacher_id != tp.id and (not _caiV or tp.id not in _caiV(t)):
                continue
        except Exception:
            if t.teacher_id != tp.id:
                continue
        if (t.kind or "normal") in ("one_shot", "rapid_revision", "project"):
            continue
        _pub = (getattr(t, "youtube_url", "") or "").strip()
        _sub = getattr(t, "submitted_at", None)
        if not (_sub or _pub):
            continue  # not made yet (still assigned/pending)
        _d = _sub or getattr(t, "created_at", None)
        if not (_d and dt0 <= _d < dt1):
            continue
        vt = (t.video_type or "").lower()
        if "short" in vt:
            shorts += 1
        elif "live" in vt:
            live += 1
        else:
            videos += 1

    doubts_assigned = db.query(Doubt).filter(
        Doubt.teacher_id == tp.id, Doubt.assigned_to_admin == False,
        Doubt.created_at >= dt0, Doubt.created_at < dt1).count()
    doubts_resolved = db.query(Doubt).filter(
        Doubt.teacher_id == tp.id, Doubt.resolved_at != None,
        Doubt.resolved_at >= dt0, Doubt.resolved_at < dt1).count()

    # Tasks — collab-aware (primary OR collaborator). Exclude projects + OLD content,
    # matching the production dashboard's "assigned / on-time" counts.
    _tcand = db.query(VideoTask).filter(
        _orV(VideoTask.teacher_id == tp.id,
             VideoTask.collab_teacher_ids.like("%" + str(tp.id) + "%")),
        VideoTask.created_at >= dt0, VideoTask.created_at < dt1).all()
    tasks_assigned = tasks_on_time = 0
    for t in _tcand:
        try:
            if t.teacher_id != tp.id and (not _caiV or tp.id not in _caiV(t)):
                continue
        except Exception:
            if t.teacher_id != tp.id:
                continue
        if bool(getattr(t, "is_old", False)):
            continue
        if (t.kind or "normal") in ("one_shot", "rapid_revision", "project"):
            continue
        if (getattr(t, "proposal_ok", "") or "") != "pending" and (getattr(t, "status", "") or "") != "rejected":
            tasks_assigned += 1
        if t.submitted_at and t.on_time is True:
            tasks_on_time += 1

    resched = db.query(RescheduleRequest).filter(
        RescheduleRequest.teacher_id == tp.id,
        RescheduleRequest.status == RescheduleStatus.approved,
        RescheduleRequest.created_at >= dt0, RescheduleRequest.created_at < dt1).count()

    # --- v83: DPP-per-chapter coverage (1 chapter = 1 DPP mandatory; part-wise OK) ---
    # Chapter "covered" hai agar: class report me dpp_given=True, YA us chapter se
    # match karta chapterwise DPP / material-dpp upload hai (month se pehle ka bhi chalega).
    # Jo completed chapter cover nahi hua -> dpp_pending me teacher ko dikhega.
    from models import DPPType as _DPPType
    def _norm(s):
        return re.sub(r"\s+", " ", (s or "").strip().lower())
    chap_refs = []
    for x in db.query(DPP).filter(DPP.teacher_id == tp.id, DPP.is_active == True).all():
        if x.dpp_type == _DPPType.chapterwise or str(x.dpp_type) in ("chapterwise", "DPPType.chapterwise"):
            if _norm(x.reference):
                chap_refs.append((_norm(x.subject), _norm(x.reference)))
    for x in db.query(Material).options(defer(Material.content_b64)).filter(Material.teacher_id == tp.id,
                                       Material.material_type == "dpp",
                                       Material.chapter != None).all():
        if _norm(x.chapter):
            chap_refs.append((_norm(x.subject), _norm(x.chapter)))
    # DppPacks are the primary DPP flow now — a chapter is covered if a pack exists for it
    try:
        for x in db.query(DppPack).filter(DppPack.teacher_id == tp.id).all():
            if _norm(getattr(x, "chapter", "")):
                chap_refs.append((_norm(x.subject), _norm(x.chapter)))
    except Exception:
        pass

    def _dpp_covered(subject, chapter):
        ns, nc = _norm(subject), _norm(chapter)
        if not nc:
            return False
        for s, r in chap_refs:
            if s and ns and s != ns:
                continue
            if r and (r in nc or nc in r):
                return True
        return False

    dpp_covered = 0
    dpp_pending = []
    for e in done:
        if bool(getattr(e, "dpp_given", False)) or _dpp_covered(e.subject, e.chapter):
            dpp_covered += 1
        else:
            dpp_pending.append({
                "chapter": e.chapter or "", "subject": e.subject or "",
                "class_name": e.class_name or "",
                "date": e.entry_date.isoformat() if e.entry_date else ""})

    return {
        "classes_scheduled": scheduled, "classes_conducted": conducted, "late_classes": late,
        "extra_reschedules": max(0, resched - 1),
        "notes_uploaded": notes, "dpp_uploaded": dpps + mat_dpp + dpp_packs,
        "dpp_covered": dpp_covered, "dpp_pending": dpp_pending,
        "tests_created": tests + mat_test + exams,
        "videos_made": videos, "live_sessions": live, "shorts_made": shorts,
        "doubts_assigned": doubts_assigned, "doubts_resolved": doubts_resolved,
        "tasks_assigned": tasks_assigned, "tasks_on_time": tasks_on_time,
    }


_RANK_COMP_LABELS = {
    "teaching": "Teaching & Class Delivery",
    "content": "Content Production",
    "targets": "Monthly Target Achievement",
    "project": "Projects (One-Shot / Revision)",
    "student_support": "Doubt Resolution (15h SLA)",
    "tests": "Tests & Assessment",
    "task_discipline": "Task Discipline",
    "consistency": "Consistency & Regularity",
    "video_initiative": "Video Initiative",
}
_RANK_COMP_ORDER = ["teaching", "content", "targets", "project", "student_support",
                    "tests", "task_discipline", "consistency", "video_initiative"]


def _teacher_score(db, tp, month):
    """SIRF ek teacher ka performance score — poora leaderboard (sab teachers) compute
    kiye BINA. Isse har payout/earnings view par DB par bahut kam load (pehle full board
    compute connection lambe hold karta tha -> QueuePool exhaustion). Team-average sirf
    tab use hota hai jab board pehle se cached ho; warna None (overall score par koi asar
    nahi — team sirf limited-workload flag/level ke liye hai). Returns (detail, metrics)."""
    import perf_engine as _pe
    cfg = _pe._pc.get_perf_config(db)
    dt0, dt1, mkey = _pe.month_bounds(month)
    team = None
    try:
        cached = _pe._board_cache_get(mkey)
        if cached and cached.get("team_avg_workload_units"):
            team = {"avg_workload_units": cached["team_avg_workload_units"]}
    except Exception:
        pass
    m = _pe.gather_metrics(db, tp, dt0, dt1, cfg)
    detail = _pe.score_from_metrics(m, cfg, team)
    return detail, m


def _contract_pay(db, tp, month, cfg):
    """FIXED-SALARY contract payout — the admin sets a fixed monthly salary; the teacher
    keeps it all when work is delivered on time. Deductions only apply for:
      • delayed tasks   (beyond the free relaxation)
      • rejected tasks  (beyond the free relaxation)
      • leave days       (admin-entered at review; per-day = salary / working_days)
    An optional per-project bonus can be added. Final payout is shown to the teacher only
    after the admin reviews the month (enters leave days & releases)."""
    from models import VideoTask, PayoutMonth
    from sqlalchemy import or_ as _orC, and_ as _andC
    from datetime import date as _date, datetime as _dtm, timedelta as _tdC
    y, m = int(month[:4]), int(month[5:7])
    start = _date(y, m, 1)
    end = _date(y + 1, 1, 1) if m == 12 else _date(y, m + 1, 1)
    dt0 = _dtm.combine(start, _dtm.min.time()); dt1 = _dtm.combine(end, _dtm.min.time())
    # P17: AS-OF boundary — current month ke liye aaj tak; past month ke liye month-end tak.
    # Isse NEXT-month ki submission purane month ka pay na badle.
    try:
        from models import ist_today as _itC
        _asof = min(_dtm.combine(_itC(), _dtm.min.time()) + _tdC(days=1), dt1)
    except Exception:
        _asof = min(_dtm.utcnow(), dt1)
    try:
        from video_tasks import _collab_all_ids as _caiC
    except Exception:
        _caiC = None
    # P17: kaam DELIVERY/submit month me count ho (created month me nahi). Tasks jo IS month me
    # submit/deliver hue (submitted_at window me) + rejected jo is month me bane. as-of cutoff.
    cand = db.query(VideoTask).filter(
        _orC(VideoTask.teacher_id == tp.id,
             VideoTask.collab_teacher_ids.like("%" + str(tp.id) + "%")),
        _orC(
            _andC(VideoTask.submitted_at != None, VideoTask.submitted_at >= dt0, VideoTask.submitted_at < _asof),
            _andC(VideoTask.created_at >= dt0, VideoTask.created_at < dt1),
        )).all()
    on_time = delayed = rejected = projects = 0
    _seen = set()
    for t in cand:
        if t.id in _seen:
            continue
        _seen.add(t.id)
        try:
            if t.teacher_id != tp.id and (not _caiC or tp.id not in _caiC(t)):
                continue
        except Exception:
            if t.teacher_id != tp.id:
                continue
        if bool(getattr(t, "is_old", False)):
            continue
        _sub_in = bool(t.submitted_at and dt0 <= t.submitted_at < _asof)
        if (getattr(t, "status", "") or "") == "rejected" or (getattr(t, "proposal_ok", "") or "") == "rejected":
            # rejected: is month me bana ho to count (created-month).
            if t.created_at and dt0 <= t.created_at < dt1:
                rejected += 1
            continue
        if (t.kind or "normal") in ("one_shot", "rapid_revision", "project"):
            # P18: POORA project complete hone par hi bonus (parent submitted_at = saare
            # chapters approved), aur woh completion IS month me (delivery month) hui ho.
            if _sub_in:
                projects += 1
            continue
        # normal content: IS month me deliver hui task hi gine; on-time = deadline tak submit.
        if _sub_in:
            if t.deadline and t.submitted_at > t.deadline:
                delayed += 1
            else:
                on_time += 1

    salary = int(getattr(cfg, "contract_base", 0) or 0)     # FIXED monthly salary
    p_rate = int(getattr(cfg, "project_rate", 0) or 0)      # optional per-project bonus
    d_relax = int(getattr(cfg, "delay_relax", 0) or 0)
    d_ded = int(getattr(cfg, "delay_deduct", 0) or 0)
    r_relax = int(getattr(cfg, "reject_relax", 0) or 0)
    r_ded = int(getattr(cfg, "reject_deduct", 0) or 0)
    wdays = max(1, int(getattr(cfg, "working_days", 26) or 26))

    # leave days + review status from the month record (admin sets these at review)
    leave_days = 0
    reviewed = False
    try:
        pm = db.query(PayoutMonth).filter(PayoutMonth.teacher_id == tp.id,
                                          PayoutMonth.month == month).first()
        if pm:
            leave_days = int(getattr(pm, "leave_days", 0) or 0)
            reviewed = bool(getattr(pm, "reviewed", False))
    except Exception:
        pass

    project_earn = projects * p_rate
    delay_extra = max(0, delayed - d_relax)
    reject_extra = max(0, rejected - r_relax)
    delay_cut = delay_extra * d_ded
    reject_cut = reject_extra * r_ded
    per_day = salary / float(wdays) if wdays else 0
    leave_cut = int(round(leave_days * per_day))
    gross = salary + project_earn
    net = max(0, gross - delay_cut - reject_cut - leave_cut)
    perfect = (delay_cut == 0 and reject_cut == 0 and leave_cut == 0 and delayed == 0 and rejected == 0)

    lines = [{"key": "salary", "label": "Fixed Monthly Salary", "detail": "as per contract",
              "weight": 0, "pct": None, "earned": salary, "na": False, "pool": salary}]
    if p_rate:
        lines.append({"key": "projects", "label": "Project Bonus",
                      "detail": "%d project%s × ₹%d" % (projects, "" if projects == 1 else "s", p_rate),
                      "weight": 0, "pct": None, "earned": project_earn, "na": False, "pool": project_earn})
    lines.append({"key": "delay_cut", "label": "Delay Deduction",
                  "detail": "%d delayed, %d free → %d × ₹%d" % (delayed, d_relax, delay_extra, d_ded),
                  "weight": 0, "pct": None, "earned": -delay_cut, "na": False, "pool": 0})
    lines.append({"key": "reject_cut", "label": "Rejection Deduction",
                  "detail": "%d rejected, %d free → %d × ₹%d" % (rejected, r_relax, reject_extra, r_ded),
                  "weight": 0, "pct": None, "earned": -reject_cut, "na": False, "pool": 0})
    lines.append({"key": "leave_cut", "label": "Leave Deduction",
                  "detail": "%d day%s × ₹%d/day (₹%d ÷ %d)" % (leave_days, "" if leave_days == 1 else "s",
                                                               int(round(per_day)), salary, wdays),
                  "weight": 0, "pct": None, "earned": -leave_cut, "na": False, "pool": 0})

    overall = round(100.0 * net / gross, 1) if gross > 0 else (100.0 if net > 0 else 0.0)
    return {"overall": overall, "max_pay": gross, "base_earned": net,
            "components": lines, "workload_level": "contract", "workload_pct": None,
            "limited_workload": False,
            "contract_stats": {"on_time": on_time, "delayed": delayed, "rejected": rejected,
                               "projects": projects, "salary": salary, "project_earn": project_earn,
                               "gross": gross, "delay_cut": delay_cut, "reject_cut": reject_cut,
                               "leave_days": leave_days, "leave_cut": leave_cut, "per_day": int(round(per_day)),
                               "working_days": wdays, "net": net, "reviewed": reviewed, "perfect": perfect}}


def _ranking_pay(db, tp, month):
    """RANKING-BASED PAYOUT — base = max monthly pay x (performance score %).
    Components leaderboard ke SAME ranking components se aate hain (workload + targets
    aware). Isse '1 class = poori pay' wala purana ratio-issue khatam, aur targets
    ranking se hi. Overachievement rupees nahi deta (payout ke liye 100% par cap).
    Agar teacher CONTRACT (task/project) mode par hai to poori tarah alag calc."""
    import perf_engine as _pe
    _cfg0 = get_pay_config(db, tp.id)
    if (getattr(_cfg0, "payout_mode", "standard") or "standard") == "contract":
        return _contract_pay(db, tp, month, _cfg0)
    cfg = get_pay_config(db, tp.id)
    max_pay = sum(int(getattr(cfg, k) or 0) for k in EARNINGS_PAY_FIELDS)
    overall = 0.0
    comps = {}
    wl_level, wl_pct, limited = "", None, False
    _calc_error = False
    try:
        detail, _m = _teacher_score(db, tp, month)
        overall = float(detail.get("overall") or 0)
        comps = detail.get("components") or {}
        wl_level = detail.get("workload_level") or ""
        wl_pct = detail.get("workload_pct")
        limited = bool(detail.get("limited_workload"))
    except Exception:
        import traceback
        traceback.print_exc()
        # P02: scoring DEPENDENCY fail hua -> ye "legitimate zero" NAHI hai. Flag karo taaki
        # finalize block ho (galat 0 freeze/pay na ho). Retry-able error.
        _calc_error = True
    pay_ratio = min(max(overall, 0.0), 100.0) / 100.0
    # Component pools come from the ADMIN-set structure amounts (image: Pay Structure),
    # NOT performance weights. So a component can never pay more than the rupees the admin
    # fixed for it: Doubt is capped at the doubt_resolution amount, Classes at class_retainer,
    # etc. Each perf component maps to a structure field; a field's rupees are split across
    # its (applicable) components by weight, and N/A components redistribute within the field.
    _FIELD_OF = {"teaching": "class_retainer", "content": "notes_dpp", "tests": "notes_dpp",
                 "student_support": "doubt_resolution", "consistency": "class_quality",
                 "task_discipline": "class_quality", "project": "project_delivery",
                 "targets": "project_delivery", "video_initiative": "project_delivery"}
    _field_amt = {f: int(getattr(cfg, f) or 0) for f in EARNINGS_PAY_FIELDS}
    ordered = [c for c in _RANK_COMP_ORDER if c in comps] + [c for c in comps if c not in _RANK_COMP_ORDER]
    _field_wsum = {}
    for c in ordered:
        cd = comps.get(c) or {}
        if cd.get("na") or cd.get("raw") is None:
            continue
        f = _FIELD_OF.get(c)
        if f:
            _field_wsum[f] = _field_wsum.get(f, 0.0) + float(cd.get("weight") or 0)
    lines = []
    total_earned = 0
    for c in ordered:
        cd = comps.get(c) or {}
        na = bool(cd.get("na") or cd.get("raw") is None)
        weight = float(cd.get("weight") or 0)
        f = _FIELD_OF.get(c)
        fw = _field_wsum.get(f, 0.0)
        pool = int(round(_field_amt.get(f, 0) * (weight / fw))) if (f and fw > 0 and not na) else 0
        if na or pool <= 0:
            earned = 0
        else:
            ach = min(float(cd.get("raw") or 0), 100.0) / 100.0
            earned = min(pool, int(round(pool * ach)))
        total_earned += earned
        lines.append({"key": c, "label": _RANK_COMP_LABELS.get(c, c.replace("_", " ").title()),
                      "detail": cd.get("detail") or "", "weight": round(weight, 1),
                      "pct": (None if na else round(float(cd.get("raw") or 0), 1)),
                      "earned": max(0, earned), "na": na, "pool": pool})
    base_earned = total_earned
    return {"overall": round(overall, 1), "max_pay": max_pay, "base_earned": base_earned,
            "components": lines, "workload_level": wl_level, "workload_pct": wl_pct,
            "limited_workload": limited, "calc_error": _calc_error}


def earnings_payload(db, tp, month, _live=False):
    """Teacher + pay config + month activity + earnings — slip/letter dono ka data.
    _live=False (default): agar month FINALIZED/credited/paid hai to frozen snapshot
    se serve karo (teacher/admin dono ko same immutable value — salary config badalne
    se purana month na badle, P05). _live=True: hamesha fresh compute (finalize ke waqt)."""
    # defensive: month hamesha valid "YYYY-MM" ho (galat/empty -> current month)
    month = (month or "").strip()
    if not (len(month) == 7 and month[4:5] == "-" and month[:4].isdigit() and month[5:7].isdigit()):
        month = _ist_now().strftime("%Y-%m")
    # ---- P05: FROZEN snapshot serve (finalized/credited/paid month immutable) ----
    if not _live:
        try:
            from models import PayoutMonth as _PM
            import json as _pj
            _rec = db.query(_PM).filter(_PM.teacher_id == tp.id, _PM.month == month).first()
            if _rec and getattr(_rec, "snapshot", None) and (_rec.status or "") in (
                    "finalized", "in_progress", "credited", "receipt_confirmed", "paid"):
                _snap = _pj.loads(_rec.snapshot)
                if isinstance(_snap, dict) and _snap.get("earnings"):
                    _snap["_frozen"] = True
                    _snap["_lifecycle"] = _rec.status
                    return _snap
        except Exception:
            pass
    _ensure_v86(db)
    cfg = get_pay_config(db, tp.id)
    act = _month_activity(db, tp, month)
    pay = {k: int(getattr(cfg, k) or 0) for k in EARNINGS_PAY_FIELDS}
    pay["payout_mode"] = getattr(cfg, "payout_mode", "standard") or "standard"
    pay["contract_notes"] = getattr(cfg, "contract_notes", "") or ""
    for _ck in ("contract_base", "task_rate", "project_rate", "working_days", "delay_relax",
                "delay_deduct", "reject_relax", "reject_deduct"):
        pay[_ck] = int(getattr(cfg, _ck, 0) or 0)
    targets = {k: int(getattr(cfg, k) or 0) for k in EARNINGS_TARGET_FIELDS}
    # v95: editable target names + admin ke custom extra targets (letter/display only)
    _DEF_LABELS = {"tests": "Weekly Tests", "videos": "Videos (One Shot/Revision)",
                   "live": "YouTube Live", "shorts": "Shorts"}
    _saved_lab = getattr(cfg, "target_labels", None) or {}
    targets["labels"] = {k: (str(_saved_lab.get(k) or "").strip()[:60] or v)
                         for k, v in _DEF_LABELS.items()}
    _cust = getattr(cfg, "custom_targets", None) or []
    targets["custom"] = [{"name": str(c.get("name") or "").strip()[:60],
                          "count": max(0, int(c.get("count") or 0))}
                         for c in _cust
                         if isinstance(c, dict) and str(c.get("name") or "").strip()][:12]
    # ---- RANKING-BASED PAYOUT: base = max monthly pay x performance score% ----
    rp = _ranking_pay(db, tp, month)
    max_pay = rp["max_pay"]
    e = {
        "perf_score": rp["overall"], "max_potential": max_pay,
        "base_earned": rp["base_earned"], "gross_earned": rp["base_earned"],
        "components": rp["components"], "workload_level": rp["workload_level"],
        "workload_pct": rp["workload_pct"], "limited_workload": rp["limited_workload"],
        "payout_mode": (getattr(cfg, "payout_mode", "standard") or "standard"),
        "contract_stats": rp.get("contract_stats"),
        "tds": 0, "other_deduct": 0,
        "calc_error": bool(rp.get("calc_error")),   # P02: scoring fail -> finalize block
    }
    _is_contract = (e["payout_mode"] == "contract")
    # ---- v86: UNPAID approved leave ka per-day deduction (complete salary se) ----
    # PAID leave (admin ne approve karte waqt 'Paid' chuna) pe koi ktaunti nahi.
    start, end = _month_range(month)
    unpaid_lv = sum(_leave_days_map(db, tp.id, start, end, unpaid_only=True).values())
    total_lv = sum(_leave_days_map(db, tp.id, start, end).values())
    dim = max(1, (end - start).days)
    per_day_sal = max_pay / dim
    lv_ded = round(per_day_sal * unpaid_lv)
    # P07: CONTRACT teacher ki leave deduction _contract_pay me HI (salary/working_days) ho
    # chuki hai (base_earned me included). Yahan global calendar-days wala lv_ded dobara mat
    # kaato — warna ek hi leave 2 baar katti thi (double charge). Single source = contract.
    if _is_contract:
        lv_ded = 0
    e["leave_unpaid_days"] = round(unpaid_lv, 1)
    e["leave_paid_days"] = round(total_lv - unpaid_lv, 1)
    e["leave_per_day"] = round(per_day_sal)
    e["leave_deduction"] = lv_ded
    # ---- reviewed & FINALIZED deductions (spec V3 deduction-review lifecycle) ----
    fin_ded = _finalized_deductions_total(db, tp.id, month)
    e["reviewed_deduction"] = fin_ded
    # ---- APPROVED dynamic incentives (spec Part 108/118): Base + Incentives - Deductions ----
    incentive = _incentive_teacher_total(db, tp.id, month)
    e["incentive"] = incentive
    e["gross_with_incentive"] = rp["base_earned"] + incentive
    e["net_payable"] = max(0, rp["base_earned"] + incentive - lv_ded - fin_ded)
    e["salary_pct"] = round(e["net_payable"] / max_pay * 100.0, 1) if max_pay else 0.0
    # ---- target-only teachers: SAME ranking-based model (koi alag est-deduction nahi) ----
    pol = _policy_dict(db, tp.id)
    target_only = bool(pol.get("disabled"))
    if target_only:
        hrs = _policy_required(pol)
        tlabel = ("min %gh/day" % hrs) if pol.get("mode") == "flexible" else ("%gh/day" % hrs)
        pol_target = {"label": tlabel, "hours": hrs, "mode": pol.get("mode")}
    else:
        pol_target = None
    name = tp.user.name if tp.user else "Teacher"
    subs = tp.subjects or []
    now = _ist_now()
    try:
        ml = datetime(int(month[:4]), int(month[5:7]), 1).strftime("%B %Y")
    except Exception:
        ml = month
    # ---- v91: digital signature details — letter/slip pe dikhane ke liye ----
    from models import TeacherContract as _TC
    _c = db.query(_TC).filter(_TC.teacher_id == tp.id).first()
    _acc = bool((getattr(tp, "letter_accept_version", 0) or 0) >= LETTER_VERSION)
    _sign = (_c.signature_name or "").strip() if (_c and _acc) else ""
    _sat = _c.accepted_at.strftime("%d %B %Y") if (_c and _acc and _c.accepted_at) else ""
    return {
        "month": month, "month_label": ml,
        "teacher": {
            "id": tp.id, "name": name,
            "employee_code": (cfg.employee_code or "").strip() or ("MVS-T-%03d" % tp.id),
            "designation": (cfg.designation or "").strip() or "Subject Teacher",
            "department": (cfg.department or "").strip() or
                          ("Academic — " + subs[0] if subs else "Academic"),
            "subjects": subs,
            "has_photo": bool(tp.photo_b64),
            "bank": (cfg.bank_name or "").strip(), "account_no": (cfg.account_no or "").strip(),
            "ifsc": (cfg.ifsc or "").strip(),
        },
        "pay": pay, "targets": targets, "activity": act, "earnings": e,
        "target_only": target_only, "policy_target": pol_target,
        "letter": {"ref": "MVS/APT/%d/%03d" % (now.year, tp.id),
                   "date": now.strftime("%d %B %Y"),
                   "configured": cfg.id is not None,
                   "accepted": _acc, "signature_name": _sign, "signed_at": _sat},
    }


@router.get("/earnings")
def teacher_earnings(month: str = "", db: Session = Depends(get_db),
                     current_user=Depends(get_teacher)):
    """Teacher ka apna earnings breakdown (appointment-letter model)."""
    tp = get_teacher_profile(current_user, db)
    month = (month or "").strip() or _ist_now().strftime("%Y-%m")
    if not re.match(r"^\d{4}-\d{2}$", month):
        raise HTTPException(status_code=400, detail="Invalid month (use YYYY-MM).")
    return earnings_payload(db, tp, month)


# Faculty Service Agreement - Table A-0: sirf GROSS salary input hoti hai,
# breakup in fixed % se automatic banta hai (sabhi teachers ke liye same).
SALARY_SPLIT = [("basic", "Basic Pay", 0.50), ("hra", "House Rent Allowance (HRA)", 0.25),
                ("conveyance", "Conveyance / Transport Allowance", 0.05),
                ("medical", "Medical Reimbursement", 0.03125),
                ("lta", "Leave Travel Allowance (LTA)", 0.04375),
                ("special_allowance", "Special Academic Allowance", 0.125)]

_CONTRACT_COLS_READY = False
def _ensure_contract_columns(db):
    """teacher_contracts me salary-breakup columns pehli use me add karta hai."""
    global _CONTRACT_COLS_READY
    if _CONTRACT_COLS_READY:
        return
    from sqlalchemy import text as _text
    cols = ["basic", "hra", "conveyance", "medical", "lta", "special_allowance"]
    for col in cols:
        for ddl in ("ALTER TABLE teacher_contracts ADD COLUMN %s INTEGER NULL" % col,):
            try:
                db.execute(_text(ddl)); db.commit(); break
            except Exception:
                db.rollback()
    _CONTRACT_COLS_READY = True

def _salary_breakup(gross):
    """Gross se agreement-ke-% me breakup. Rounding ke baad total gross ke
    barabar rahe, isliye last component adjust hota hai."""
    gross = int(gross or 0)
    out, used = {}, 0
    for i, (k, _lbl, pct) in enumerate(SALARY_SPLIT):
        if i == len(SALARY_SPLIT) - 1:
            v = gross - used
        else:
            v = round(gross * pct)
            used += v
        out[k] = max(0, v)
    return out

# Annexure A (Penalty & Deduction Schedule) se auto rules - naye contract me pre-fill
DEFAULT_CONTRACT_RULES = """Har class scheduled time par shuru hogi; bina prior intimation ke 15 minute se zyada der ho to class delayed/missed mani jayegi.
Month me sirf 1 approved class re-scheduling allowed hai; uske baad har approved re-schedule par Rs 300/-, aur bina intimation/approval ke re-schedule par Rs 600/- per class deduction lagega.
Class notes, DPP aur lecture report har class ke baad prescribed interval me upload karna compulsory hai; delay par 1st instance Rs 200/-, 2nd Rs 400/-, 3rd aur uske baad har instance par Rs 700/- auto-deduction hoga.
Portal ke student doubts average 15 hours ke andar resolve karna zaroori hai; is 15 hours SLA se zyada delay par doubt resolution component ke payout me proportional kami hogi.
Shorts, strategy, promotional aur recording tasks deadline tak submit karo; 1st delay par warning, 2nd delay se Rs 100/- per day deduction submission tak lagega.
Har Sunday doubt class + DPP solutions discussion compulsory hai.
Monthly payout portal verification ke baad next month ki first week me process hoga; salary confidential hai aur payout ke liye sirf designated Account Manager se contact karna hai."""

def _contract_out(c, teacher_name=""):
    gross = (c.base_salary or 0) + (c.allowances or 0)
    if c.basic is not None:
        brk = {"basic": c.basic, "hra": c.hra, "conveyance": c.conveyance,
               "medical": c.medical, "lta": c.lta, "special_allowance": c.special_allowance}
    else:
        brk = _salary_breakup(gross)
    brk_lbl = [{"key": k, "label": lbl, "amount": brk[k]} for k, lbl, _p in SALARY_SPLIT]
    return {
        "exists": True, "teacher_name": teacher_name,
        "designation": c.designation or "Subject Teacher",
        "joining_date": str(c.joining_date) if c.joining_date else None,
        "base_salary": c.base_salary or 0, "allowances": c.allowances or 0,
        "gross_salary": gross, "breakup": brk_lbl,
        "working_days": c.working_days or 26,
        "per_day_rate": round((c.base_salary or 0) / (c.working_days or 26)),
        "rules": [r.strip() for r in (c.rules_text or "").splitlines() if r.strip()],
        "accepted": bool(c.accepted),
        "accepted_at": c.accepted_at.strftime("%d %b %Y, %I:%M %p") if c.accepted_at else None,
        "signature_name": c.signature_name
    }

# ===== ATTENDANCE =====
@router.get("/attendance/today")
def attendance_today(db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    tp = _teacher_report_profile(db, current_user)
    from models import TeacherAttendance
    _ensure_geofence(db)
    now = _ist_now(); today = now.date()
    a = db.query(TeacherAttendance).filter(
        TeacherAttendance.teacher_id == tp.id, TeacherAttendance.att_date == today).first()
    pol = _policy_dict(db, tp.id)
    req = _policy_required(pol)
    # live progress: abhi tak kitne counted hours (punch-out se pehle bhi)
    live_net = None
    if a and a.punch_in:
        end_ref = a.punch_out or now
        gross = (end_ref - a.punch_in).total_seconds() / 3600.0
        brk = (pol.get("break_minutes") or 0) / 60.0 if pol.get("work_type") == "full_time" else 0.0
        live_net = round(max(0.0, gross - brk), 2)
    return {
        "date": str(today), "day": today.strftime("%A"),
        "server_time": now.strftime("%I:%M:%S %p"),
        "punch_in": _fmt_t(a.punch_in if a else None),
        "punch_out": _fmt_t(a.punch_out if a else None),
        "hours": _att_hours(a),
        "net_hours": live_net, "required_hours": req,
        "extra_hours": round(max(0.0, (live_net or 0) - req), 2) if (live_net and pol.get("mode") != "flexible") else 0.0,
        "on_track": bool(live_net is not None and live_net >= req),
        "policy": {**pol, "required": req, "label": _policy_label(pol)}
    }

@router.get("/work-policy")
def teacher_work_policy(db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    """Teacher ko apni admin-set work timing dikhane ke liye (read-only)."""
    tp = get_teacher_profile(current_user, db)
    return _teacher_work_policy_for(db, tp.id)


def _teacher_work_policy_for(db, teacher_id):
    pol = _policy_dict(db, teacher_id)
    return {"policy": {**pol, "required": _policy_required(pol), "label": _policy_label(pol)}}

# ===== v86 MIGRATION (leave paid flag, notif image, resched tracking) =====
_V86_READY = False
def _ensure_v86(db):
    """v86 ke naye columns pehli use me add karta hai (MySQL/SQLite dono safe)."""
    global _V86_READY
    if _V86_READY:
        return
    from sqlalchemy import text as _text
    for stmt in [
        "ALTER TABLE teacher_leaves ADD COLUMN paid BOOLEAN DEFAULT FALSE",
        "ALTER TABLE notifications ADD COLUMN image_url VARCHAR(500) NULL",
        "ALTER TABLE timetable_entries ADD COLUMN resched_by VARCHAR(20) NULL",
        "ALTER TABLE reschedule_requests ADD COLUMN tt_entry_id INTEGER NULL",
        "ALTER TABLE teacher_pay_configs ADD COLUMN payout_mode VARCHAR(20) DEFAULT 'standard'",
        "ALTER TABLE teacher_pay_configs ADD COLUMN contract_base INTEGER DEFAULT 0",
        "ALTER TABLE teacher_pay_configs ADD COLUMN task_rate INTEGER DEFAULT 0",
        "ALTER TABLE teacher_pay_configs ADD COLUMN project_rate INTEGER DEFAULT 0",
        "ALTER TABLE teacher_pay_configs ADD COLUMN delay_relax INTEGER DEFAULT 0",
        "ALTER TABLE teacher_pay_configs ADD COLUMN delay_deduct INTEGER DEFAULT 0",
        "ALTER TABLE teacher_pay_configs ADD COLUMN reject_relax INTEGER DEFAULT 0",
        "ALTER TABLE teacher_pay_configs ADD COLUMN reject_deduct INTEGER DEFAULT 0",
        "ALTER TABLE teacher_pay_configs ADD COLUMN contract_notes VARCHAR(600) DEFAULT ''",
        "ALTER TABLE teacher_pay_configs ADD COLUMN working_days INTEGER DEFAULT 26",
        "ALTER TABLE payout_months ADD COLUMN leave_days INTEGER DEFAULT 0",
        "ALTER TABLE payout_months ADD COLUMN reviewed BOOLEAN DEFAULT FALSE",
    ]:
        try:
            db.execute(_text(stmt)); db.commit()
        except Exception:
            db.rollback()
    _V86_READY = True

# ===== GEOFENCE (punch sirf office ke radius me) =====
_GEOFENCE_READY = False
def _ensure_geofence(db):
    """app_settings table + attendance ke location columns pehli use me bana/add karta hai."""
    global _GEOFENCE_READY
    if _GEOFENCE_READY:
        return
    from sqlalchemy import text as _text
    try:
        db.execute(_text("CREATE TABLE IF NOT EXISTS app_settings (key VARCHAR(50) PRIMARY KEY, value TEXT NULL)"))
        db.commit()
    except Exception:
        db.rollback()
    for col in ["in_lat FLOAT NULL", "in_lng FLOAT NULL", "in_dist INTEGER NULL", "in_office VARCHAR(80) NULL",
                "out_lat FLOAT NULL", "out_lng FLOAT NULL", "out_dist INTEGER NULL", "out_office VARCHAR(80) NULL"]:
        try:
            db.execute(_text("ALTER TABLE teacher_attendance ADD COLUMN %s" % col)); db.commit()
        except Exception:
            db.rollback()
    _GEOFENCE_READY = True

def _office_list(db):
    """Admin ke saare office branches: [{'name','lat','lng','radius'}, ...]. Empty list = geofence off."""
    from models import AppSetting
    import json as _json
    try:
        rows = {r.key: (r.value or "") for r in db.query(AppSetting).filter(
            AppSetting.key.in_(["offices", "office_lat", "office_lng", "office_radius"])).all()}
    except Exception:
        return []
    out = []
    raw = rows.get("offices") or ""
    if raw:
        try:
            data = _json.loads(raw)
            if isinstance(data, list):
                for o in data:
                    try:
                        lat = float(o.get("lat")); lng = float(o.get("lng"))
                        radius = float(o.get("radius") or 30)
                        name = str(o.get("name") or "Office").strip()[:80] or "Office"
                    except Exception:
                        continue
                    if -90 <= lat <= 90 and -180 <= lng <= 180 and radius > 0:
                        out.append({"name": name, "lat": lat, "lng": lng, "radius": radius})
        except Exception:
            out = []
    if not out and rows.get("office_lat"):
        # purana single-office setup -> auto migrate (naam "Main Office")
        try:
            lat = float(rows.get("office_lat")); lng = float(rows.get("office_lng") or "")
            radius = float(rows.get("office_radius") or 30)
            if -90 <= lat <= 90 and -180 <= lng <= 180 and radius > 0:
                out = [{"name": "Main Office", "lat": lat, "lng": lng, "radius": radius}]
        except Exception:
            out = []
    return out

def _office_ips(db):
    """Office ke broadband/WiFi ke public IPs — in se aaye punch GPS ke bina allowed."""
    from models import AppSetting
    import json as _json
    try:
        row = db.query(AppSetting).filter(AppSetting.key == "office_ips").first()
        data = _json.loads(row.value) if row and row.value else []
        # v121: IP count limit hata di (19+ office WiFis). Reader ka [:10] cap bug tha —
        # 10 se aage waale IPs padhe hi nahi jaate the, isliye naya IP save karne par bhi
        # recognize nahi hota tha aur wapas "New IPs" me aa jaata tha. Ab poori list padho.
        return [str(ip).strip() for ip in data if str(ip).strip()] if isinstance(data, list) else []
    except Exception:
        return []

# =============================================================================
# OFFICE-IP MATCHING (exact IP + CIDR range + wildcard) — bulletproof attendance
# -----------------------------------------------------------------------------
# Kyun: office broadband (Excitel jaisa) har reconnect pe usi subnet se ALAG public
# IP deta hai (dynamic pool). Ek-ek IP add karke us rotation ko pakad paana namumkin
# hai -> teacher bar-bar block hote the. Ab admin poori range ek baar whitelist kar
# sakta hai (jaise 146.196.33.0/24  ya  146.196.33.*) aur us block ka KOI bhi IP
# match ho jaata hai. Exact IPs, CIDR, aur wildcard teeno support karte hain.
# =============================================================================
def _norm_ip_entry(entry):
    """Whitelist entry ko canonical form me laao.
    Accept: exact IPv4/IPv6, CIDR (a.b.c.0/24), wildcard (a.b.c.* / a.b.*.*).
    Return: cleaned string ("146.196.33.0/24" ya "146.196.33.141") ya None (invalid)."""
    import ipaddress as _ip
    e = str(entry or "").strip()
    if not e:
        return None
    # wildcard -> CIDR
    if "*" in e:
        parts = e.split(".")
        if len(parts) != 4:
            return None
        nums, wild, seen = [], 0, False
        for p in parts:
            if p == "*":
                seen = True; wild += 1; nums.append("0")
            else:
                if seen:
                    return None  # non-contiguous like 1.*.3.* not allowed
                if not (p.isdigit() and 0 <= int(p) <= 255):
                    return None
                nums.append(p)
        if wild == 0 or wild > 3:
            return None
        prefix = 32 - 8 * wild
        try:
            return str(_ip.ip_network("%s/%d" % (".".join(nums), prefix), strict=False))
        except Exception:
            return None
    # CIDR or exact
    try:
        if "/" in e:
            return str(_ip.ip_network(e, strict=False))
        return str(_ip.ip_address(e))
    except Exception:
        return None

def _ip_in_office(client_ip, entries):
    """True agar client_ip kisi bhi whitelist entry (exact / CIDR / wildcard) me aata hai."""
    import ipaddress as _ip
    c = str(client_ip or "").strip()
    if not c:
        return False
    try:
        cip = _ip.ip_address(c)
    except Exception:
        return False
    for e in (entries or []):
        e = str(e or "").strip()
        if not e:
            continue
        try:
            if "/" in e:
                if cip in _ip.ip_network(e, strict=False):
                    return True
            elif "*" in e:
                n = _norm_ip_entry(e)
                if n and cip in _ip.ip_network(n, strict=False):
                    return True
            else:
                if cip == _ip.ip_address(e):
                    return True
        except Exception:
            if c == e:      # last-resort exact string compare
                return True
    return False

def _ignored_ips(db):
    """Admin ne jinhe 'Remove' (dismiss) kiya — ye IPs 'New IPs' me dubara nahi dikhte,
    aur inka punch-attempt log bhi nahi hota."""
    from models import AppSetting
    import json as _json
    try:
        row = db.query(AppSetting).filter(AppSetting.key == "ignored_ips").first()
        data = _json.loads(row.value) if row and row.value else []
        return [str(ip).strip() for ip in data if str(ip).strip()] if isinstance(data, list) else []
    except Exception:
        return []

def _log_unknown_ip(db, ip):
    """Geofence ke bahar/GPS-fail punch try karne wala IP (office WiFi list me nahi) — admin ko dikhane ke liye."""
    from models import AppSetting
    import json as _json
    ip = (ip or "").strip()
    if not ip:
        return
    # Jo IP already kisi office range/CIDR me aata hai use "New IP" me mat dikhao (warna
    # range whitelist hone ke baad bhi noise aata rahega). Dismiss-kiye IP/range bhi skip.
    try:
        if _ip_in_office(ip, _office_ips(db)) or _ip_in_office(ip, _ignored_ips(db)):
            return
    except Exception:
        pass
    try:
        row = db.query(AppSetting).filter(AppSetting.key == "unknown_ips").first()
        if not row:
            row = AppSetting(key="unknown_ips", value="[]"); db.add(row)
        try:
            data = _json.loads(row.value or "[]")
            if not isinstance(data, list):
                data = []
        except Exception:
            data = []
        data = [x for x in data if isinstance(x, dict) and x.get("ip") != ip]
        data.insert(0, {"ip": ip, "at": _ist_now().strftime("%d %b %Y, %I:%M %p")})
        row.value = _json.dumps(data[:15])
        db.commit()
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass

def _client_ip(request):
    """Railway/proxy ke peeche real client IP (X-Forwarded-For ka pehla)."""
    try:
        xff = request.headers.get("x-forwarded-for", "") if request else ""
        if xff:
            return xff.split(",")[0].strip()
        return request.client.host if request and request.client else ""
    except Exception:
        return ""

def _nearest_office(offices, lat, lng):
    """Sabse nazdeek branch aur uska distance (m)."""
    best, best_d = None, None
    for o in offices:
        d = _haversine_m(lat, lng, o["lat"], o["lng"])
        if best is None or d < best_d:
            best, best_d = o, d
    return best, (int(round(best_d)) if best_d is not None else None)

def _haversine_m(lat1, lng1, lat2, lng2):
    """Do GPS points ke beech ka distance, meters me."""
    from math import radians, sin, cos, asin, sqrt
    R = 6371000.0
    p1, p2 = radians(lat1), radians(lat2)
    dp = radians(lat2 - lat1)
    dl = radians(lng2 - lng1)
    h = sin(dp / 2) ** 2 + cos(p1) * cos(p2) * sin(dl / 2) ** 2
    return 2 * R * asin(sqrt(h))

def _geofence_check(db, lat, lng, accuracy, client_ip=""):
    """Punch verify — DO me se koi ek sahi ho:
      (A) GPS office ke radius ke andar ho, YA
      (B) teacher office ki apni BROADBAND WiFi par ho (registered office IP).

    Kyun hybrid: upper floors par GPS indoors reliable nahi (5000m tak error aata hai), isliye
    building ke andar hone ka pakka signal = office WiFi. Poori building ek hi broadband/WiFi par
    hoti hai -> kisi bhi floor se verify. Ground floor/bahar ke liye GPS.
    Ghar se: na office WiFi (alag IP) na GPS radius me -> BLOCK.

    ** SURAKSHA (bahut zaroori) **: office WiFi list me SIRF office ki BROADBAND WiFi ka public IP
    daalna. Mobile data/hotspot (carrier CGNAT) ka IP ghar se bhi office jaisa match ho sakta hai
    -> wo NAHI daalna (warna ghar se punch ka loophole wapas aa jayega).
    Returns (office|None, dist_m|None). Fail -> HTTPException."""
    offices = _office_list(db)
    if not offices:
        return None, None      # geofence off (koi office set hi nahi)
    # (A) GPS check — accurate ho to
    try:
        acc = float(accuracy) if accuracy is not None else None
    except Exception:
        acc = None
    gps_valid = (lat is not None and lng is not None and acc is not None and 0 < acc <= 80)
    if gps_valid:
        office, dist = _nearest_office(offices, float(lat), float(lng))
        if dist is not None and dist <= office["radius"] + min(acc, 20):
            return office, dist        # GPS ne radius ke andar confirm kiya -> ALLOW
    # (B) Office broadband WiFi check — upper floors / indoor GPS-fail ke liye
    ips = _office_ips(db)
    if client_ip and ips and _ip_in_office(client_ip, ips):
        d = None
        near = offices[0]
        if lat is not None and lng is not None:
            near, d = _nearest_office(offices, float(lat), float(lng))
        # SAFETY (Excitel jaisa broadband kabhi CGNAT/shared-IP hota hai): agar GPS ACCURATE ho
        # (acc chhota, ~60m tak) aur phir bhi office se BAHUT door (>600m) ho, to block — accurate
        # GPS door matlab sach me ghar. Upper-floor ka GPS INACCURATE (bada acc) hota hai -> wo is
        # check me nahi aayega, WiFi se allow ho jayega. Isse shared-IP wala loophole bhi band.
        if d is not None and acc is not None and 0 < acc <= 60 and d > 600:
            if client_ip:
                try: _log_unknown_ip(db, client_ip)
                except Exception: pass
            raise HTTPException(status_code=403, detail="outside|%s|%d|%d" % (near["name"], int(d), int(near["radius"])))
        return {"name": near["name"], "wifi": True}, d   # office WiFi -> ALLOW (any floor)
    # (C) na GPS-inside, na office WiFi -> BLOCK (+ admin ko IP log)
    if client_ip:
        try:
            _log_unknown_ip(db, client_ip)
        except Exception:
            pass
    if not gps_valid:
        raise HTTPException(status_code=400, detail="Location required. Mobile (Chrome/Safari) me accurate GPS 'Allow' karo, YA office ki WiFi se connect ho kar punch karo.")
    office, dist = _nearest_office(offices, float(lat), float(lng))
    raise HTTPException(status_code=403, detail="outside|%s|%d|%d" % (office["name"], int(dist or 0), int(office["radius"])))

@router.get("/geofence")
def teacher_geofence_status(db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    """Punch card pe dikhane ke liye: geofence on hai ya nahi + radius."""
    _ensure_geofence(db)
    offices = _office_list(db)
    if not offices:
        return {"active": False, "offices": []}
    return {"active": True, "offices": [{"name": o["name"], "radius": int(o["radius"])} for o in offices]}

@router.post("/attendance/punch-in")
def punch_in(request: Request, payload: dict = Body(default={}), db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    tp = get_teacher_profile(current_user, db)
    from models import TeacherAttendance
    if _policy_dict(db, tp.id).get("disabled"):
        raise HTTPException(status_code=403, detail="Punch attendance is disabled for you on this portal — target-only mode")
    _ensure_geofence(db)
    office, dist = _geofence_check(db, payload.get("lat"), payload.get("lng"), payload.get("accuracy"), _client_ip(request))
    now = _ist_now(); today = now.date()
    a = db.query(TeacherAttendance).filter(
        TeacherAttendance.teacher_id == tp.id, TeacherAttendance.att_date == today).first()
    if a and a.punch_in:
        raise HTTPException(status_code=400, detail=f"You already punched in today at {_fmt_t(a.punch_in)}")
    if not a:
        a = TeacherAttendance(teacher_id=tp.id, att_date=today)
        db.add(a)
    a.punch_in = now
    wifi = bool(office and office.get("wifi"))
    if office:
        if payload.get("lat") is not None and payload.get("lng") is not None and not wifi:
            a.in_lat = float(payload.get("lat")); a.in_lng = float(payload.get("lng"))
        a.in_dist = dist if dist is not None else 0
        a.in_office = office["name"]
    db.commit()
    msg = f"Punched in at {_fmt_t(now)}"
    if office:
        msg += " (%s - Office WiFi)" % office["name"] if wifi else " (%s - office se %dm)" % (office["name"], dist)
    return {"message": msg, "punch_in": _fmt_t(now), "distance": dist,
            "office": office["name"] if office else None, "wifi": wifi}

@router.post("/attendance/punch-out")
def punch_out(request: Request, payload: dict = Body(default={}), db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    tp = get_teacher_profile(current_user, db)
    from models import TeacherAttendance
    if _policy_dict(db, tp.id).get("disabled"):
        raise HTTPException(status_code=403, detail="Punch attendance is disabled for you on this portal — target-only mode")
    _ensure_geofence(db)
    office, dist = _geofence_check(db, payload.get("lat"), payload.get("lng"), payload.get("accuracy"), _client_ip(request))
    now = _ist_now(); today = now.date()
    a = db.query(TeacherAttendance).filter(
        TeacherAttendance.teacher_id == tp.id, TeacherAttendance.att_date == today).first()
    if not a or not a.punch_in:
        raise HTTPException(status_code=400, detail="Please punch in first")
    if a.punch_out:
        raise HTTPException(status_code=400, detail=f"You already punched out today at {_fmt_t(a.punch_out)}")
    gap_h = (now - a.punch_in).total_seconds() / 3600.0
    if gap_h < MIN_PRESENT_HOURS and not payload.get("confirm"):
        # 1 ghante se pehle punch-out: accidental press se bachne ke liye confirm maango.
        mins = int(gap_h * 60)
        return {"need_confirm": True, "hours": round(gap_h, 2),
                "message": f"Only {mins} min worked — you will be marked Present (Short) today. "
                           f"To confirm, press PUNCH OUT again."}
    a.punch_out = now
    wifi = bool(office and office.get("wifi"))
    if office:
        if payload.get("lat") is not None and payload.get("lng") is not None and not wifi:
            a.out_lat = float(payload.get("lat")); a.out_lng = float(payload.get("lng"))
        a.out_dist = dist if dist is not None else 0
        a.out_office = office["name"]
    db.commit()
    # policy-aware result: net = gap - lunch break (full time); short = required se kam
    pol = _policy_dict(db, tp.id)
    req = _policy_required(pol)
    net = _net_hours(a, pol)
    extra = _extra_hours(a, pol)
    short = (net or 0) < req
    msg = f"Punched out at {_fmt_t(now)}"
    if office:
        msg += " (%s - Office WiFi)" % office["name"] if wifi else " (%s - office se %dm)" % (office["name"], dist)
    if short:
        msg += " — Present (Short): %sh of %sh" % (net, req)
    elif extra > 0:
        msg += " — Extra %sh today" % extra
    return {"message": msg, "punch_out": _fmt_t(now), "hours": _att_hours(a),
            "net_hours": net, "required_hours": req, "extra_hours": extra,
            "short": short, "present": True, "distance": dist,
            "office": office["name"] if office else None, "wifi": wifi}

@router.get("/attendance/history")
def attendance_history(month: str = "", db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    tp = _teacher_report_profile(db, current_user)
    from models import TeacherAttendance
    _ensure_geofence(db)
    start, end = _month_range(month)
    rows = db.query(TeacherAttendance).filter(
        TeacherAttendance.teacher_id == tp.id,
        TeacherAttendance.att_date >= start, TeacherAttendance.att_date < end
    ).order_by(TeacherAttendance.att_date.desc()).all()
    lvmap = _leave_days_map(db, tp.id, start, end)

    pol = _policy_dict(db, tp.id)
    req = _policy_required(pol)

    def _st(r):
        return _day_status(r, pol) if (r and (r.punch_in or r.punch_out)) else ""

    out = [{"date": str(r.att_date), "day": r.att_date.strftime("%A"),
            "punch_in": _fmt_t(r.punch_in), "punch_out": _fmt_t(r.punch_out),
            "hours": _att_hours(r), "net_hours": _net_hours(r, pol),
            "extra_hours": _extra_hours(r, pol), "required_hours": req,
            "status": _st(r)} for r in rows]
    total_hours = round(sum(x["net_hours"] or 0 for x in out), 1)
    extra_hours = round(sum(x["extra_hours"] or 0 for x in out), 1)
    full_days = sum(1 for r in rows if _day_status(r, pol) == "present")
    short_days = sum(1 for r in rows if _day_status(r, pol) == "short")
    present_days = full_days + short_days      # short day bhi PRESENT hi count hota hai
    today = _ist_now().date()
    leave_days = round(sum(v for d, v in lvmap.items()), 1)
    leave_elapsed = round(sum(v for d, v in lvmap.items() if d <= today), 1)
    elapsed = _elapsed_days(start, end)
    absent_days = max(0, round(elapsed - present_days - leave_elapsed))
    # leave dates list (calendar me blue dikhane ke liye)
    leave_dates = sorted(str(d) for d in lvmap.keys())
    return {"month": start.strftime("%Y-%m"), "rows": out,
            "present_days": present_days, "full_days": full_days, "short_days": short_days,
            "leave_days": leave_days, "absent_days": absent_days,
            "leave_dates": leave_dates, "elapsed_days": elapsed,
            "min_hours": MIN_PRESENT_HOURS, "required_hours": req,
            "extra_hours": extra_hours,
            "policy": {**pol, "required": req, "label": _policy_label(pol)},
            "total_hours": total_hours}


# ===== LEAVE REQUESTS (apply -> admin approve/reject) =====
@router.post("/leaves/apply")
def leave_apply(payload: dict = Body(...), db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    tp = get_teacher_profile(current_user, db)
    from models import TeacherLeave, User
    try:
        sd = date.fromisoformat((payload.get("start_date") or "")[:10])
        ed = date.fromisoformat((payload.get("end_date") or "")[:10])
    except Exception:
        raise HTTPException(400, "Valid start and end dates are required (YYYY-MM-DD)")
    if ed < sd:
        raise HTTPException(400, "End date cannot be before the start date")
    if (ed - sd).days > 60:
        raise HTTPException(400, "Leave cannot be longer than 60 days")
    ltype = (payload.get("leave_type") or "full").strip().lower()
    if ltype not in ("full", "half"):
        ltype = "full"
    if ltype == "half" and sd != ed:
        raise HTTPException(400, "Half day leave must start and end on the same date")
    reason = (payload.get("reason") or "").strip()
    if len(reason) < 3:
        raise HTTPException(400, "Please write a short reason for the leave")
    overlap = db.query(TeacherLeave).filter(
        TeacherLeave.teacher_id == tp.id,
        TeacherLeave.status.in_(["pending", "approved"]),
        TeacherLeave.start_date <= ed, TeacherLeave.end_date >= sd).first()
    if overlap:
        raise HTTPException(400, "A leave request already exists for overlapping dates "
                                 f"({overlap.start_date} to {overlap.end_date} — {overlap.status})")
    lv = TeacherLeave(teacher_id=tp.id, start_date=sd, end_date=ed,
                      leave_type=ltype, reason=reason, status="pending")
    db.add(lv)
    uname = current_user.name if current_user else "A teacher"
    admins = db.query(User).filter(User.role == "admin", User.is_active == True).all()
    for a in admins:
        db.add(Notification(user_id=a.id, title="🌴 New Leave Request",
                            message=f'{uname} requested leave from {sd.strftime("%d %b")} to {ed.strftime("%d %b")} '
                                    f'({"Half day" if ltype == "half" else "Full day"}): {reason}. '
                                    f'Review it in Attendance > Leave Requests.',
                            notif_type="leave"))
    db.commit()
    return {"ok": True, "id": lv.id}


@router.get("/leaves/my")
def leave_my(db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    tp = get_teacher_profile(current_user, db)
    from models import TeacherLeave
    rows = (db.query(TeacherLeave).filter(TeacherLeave.teacher_id == tp.id)
            .order_by(TeacherLeave.created_at.desc()).limit(50).all())
    return {"leaves": [{
        "id": r.id, "start_date": str(r.start_date), "end_date": str(r.end_date),
        "leave_type": r.leave_type, "reason": r.reason or "",
        "status": r.status, "admin_remark": r.admin_remark or "",
        "reviewed_at": r.reviewed_at.strftime("%d %b %Y, %I:%M %p") if r.reviewed_at else "",
        "created_at": r.created_at.strftime("%d %b %Y") if r.created_at else "",
    } for r in rows]}

# ===== CONTRACT (APPOINTMENT LETTER) =====
@router.get("/contract")
def my_contract(db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    tp = get_teacher_profile(current_user, db)
    from models import TeacherContract
    c = db.query(TeacherContract).filter(TeacherContract.teacher_id == tp.id).first()
    if not c:
        return {"exists": False}
    return _contract_out(c, current_user.name)

@router.post("/contract/accept")
def accept_contract(payload: dict, db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    tp = get_teacher_profile(current_user, db)
    from models import TeacherContract
    c = db.query(TeacherContract).filter(TeacherContract.teacher_id == tp.id).first()
    if not c:
        raise HTTPException(status_code=404, detail="No appointment letter found for you")
    sig = (payload.get("signature_name") or "").strip()
    if len(sig) < 3:
        raise HTTPException(status_code=400, detail="Please type your full name as your digital signature")
    if not c.accepted:
        c.accepted = True
        c.accepted_at = _ist_now()
        c.signature_name = sig
        db.commit()
    return {"message": "Appointment letter accepted", "accepted_at": c.accepted_at.strftime("%d %b %Y, %I:%M %p")}

# ===== v89: PAYOUT GATE — letter accept (v2) + passcode lock + admin-approved reset =====
LETTER_VERSION = 2  # naya payout system — purane accept (v1/NULL) invalid, dubara sign hoga
_V89_READY = False

def _ensure_v89(db):
    """v89 ke naye columns pehli use me add karta hai (MySQL/SQLite dono safe)."""
    global _V89_READY
    if _V89_READY:
        return
    from sqlalchemy import text as _text
    for stmt in [
        "ALTER TABLE teacher_profiles ADD COLUMN urgent_enabled BOOLEAN DEFAULT TRUE",
        "ALTER TABLE teacher_profiles ADD COLUMN payout_passcode VARCHAR(255) NULL",
        "ALTER TABLE teacher_profiles ADD COLUMN letter_accept_version INTEGER DEFAULT 0",
        "ALTER TABLE teacher_profiles ADD COLUMN passcode_reset_pending BOOLEAN DEFAULT FALSE",
    ]:
        try:
            db.execute(_text(stmt)); db.commit()
        except Exception:
            db.rollback()
    _V89_READY = True

try:
    from security import verify_password as _sec_verify
except Exception:
    _sec_verify = None

def _passcode_ok(plain, hashed):
    if not hashed:
        return False
    if _sec_verify is not None:
        try:
            return bool(_sec_verify(plain, hashed))
        except Exception:
            pass
    from security import hash_password as _hp
    return _hp(plain) == hashed

def _payout_status(tp):
    return {
        "letter_version": LETTER_VERSION,
        "letter_accepted": bool((tp.letter_accept_version or 0) >= LETTER_VERSION),
        "passcode_set": bool(tp.payout_passcode),
        "reset_pending": bool(tp.passcode_reset_pending),
        "remark": tp.letter_remark or "",
        "remark_status": tp.letter_remark_status or "",
        "remark_reply": tp.letter_remark_reply or "",
    }

@router.get("/payout/status")
def payout_gate_status(db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    """Payout section ka lock status — letter accept hua? passcode set? reset pending? remark?"""
    _ensure_v89(db)
    _ensure_v90(db)
    tp = get_teacher_profile(current_user, db)
    st = _payout_status(tp)
    try:
        st["payout_mode"] = getattr(get_pay_config(db, tp.id), "payout_mode", "standard") or "standard"
    except Exception:
        st["payout_mode"] = "standard"
    return st

@router.post("/payout/accept-letter")
def payout_accept_letter(payload: dict, db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    """Payout kholne se pehle appointment letter ka digital sign (current version)."""
    _ensure_v89(db)
    tp = get_teacher_profile(current_user, db)
    sig = (payload.get("signature_name") or "").strip()
    if len(sig) < 3:
        raise HTTPException(status_code=400, detail="Please type your full name as your digital signature")
    tp.letter_accept_version = LETTER_VERSION
    from models import TeacherContract
    c = db.query(TeacherContract).filter(TeacherContract.teacher_id == tp.id).first()
    if not c:
        # v91: contract row na ho to bana do — signature kabhi lose nahi hona chahiye
        c = TeacherContract(teacher_id=tp.id)
        db.add(c)
    c.accepted = True
    c.accepted_at = _ist_now()
    c.signature_name = sig
    db.commit()
    return {"message": "Appointment letter accepted", **_payout_status(tp)}

@router.post("/payout/set-passcode")
def payout_set_passcode(payload: dict, db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    """Letter accept ke baad 4-6 digit passcode create."""
    _ensure_v89(db)
    tp = get_teacher_profile(current_user, db)
    if (tp.letter_accept_version or 0) < LETTER_VERSION:
        raise HTTPException(status_code=400, detail="Please accept the appointment letter first.")
    if tp.passcode_reset_pending:
        raise HTTPException(status_code=400, detail="A reset request is already pending with the admin — please wait for approval.")
    code = (payload.get("passcode") or "").strip()
    if not re.fullmatch(r"\d{4,6}", code or ""):
        raise HTTPException(status_code=400, detail="Passcode must be 4–6 digits.")
    from security import hash_password as _hp
    tp.payout_passcode = _hp(code)
    db.commit()
    return {"message": "Passcode created successfully — payout is now unlocked.", **_payout_status(tp)}

@router.post("/payout/verify-passcode")
def payout_verify_passcode(payload: dict, db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    """Payout unlock — passcode check. Galat pe 403."""
    _ensure_v89(db)
    tp = get_teacher_profile(current_user, db)
    if not tp.payout_passcode:
        raise HTTPException(status_code=400, detail="No passcode has been set yet.")
    code = (payload.get("passcode") or "").strip()
    if not _passcode_ok(code, tp.payout_passcode):
        raise HTTPException(status_code=403, detail="Incorrect passcode — please try again.")
    return {"ok": True, **_payout_status(tp)}

@router.post("/payout/request-passcode-reset")
def payout_request_passcode_reset(db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    """Reset request ADMIN ke paas jaati hai — approve hone pe hi reset hota hai
    (admin pehle teacher se confirm karega ki request usi ne bheji)."""
    _ensure_v89(db)
    tp = get_teacher_profile(current_user, db)
    if tp.passcode_reset_pending:
        return {"message": "A reset request is already pending with the admin.", **_payout_status(tp)}
    tp.passcode_reset_pending = True
    for adm in db.query(User).filter(User.role == "admin").all():
        db.add(Notification(
            user_id=adm.id,
            title="Passcode Reset Request",
            message=f"{current_user.name} has requested a payout passcode reset. Please confirm with the teacher, then approve or reject it in the Approvals section.",
            notif_type="passcode_reset_request"))
    db.commit()
    return {"message": "Reset request sent to the admin — once approved, you can set a new passcode.", **_payout_status(tp)}

# ===== v90: LETTER REMARKS — accept se pehle doubt bhejo, admin reply kare =====
_V90_READY = False

def _ensure_v90(db):
    """v90 ke remark columns pehli use me add karta hai (MySQL/SQLite dono safe)."""
    global _V90_READY
    if _V90_READY:
        return
    from sqlalchemy import text as _text
    for stmt in [
        "ALTER TABLE teacher_profiles ADD COLUMN letter_remark TEXT NULL",
        "ALTER TABLE teacher_profiles ADD COLUMN letter_remark_status VARCHAR(20) NULL",
        "ALTER TABLE teacher_profiles ADD COLUMN letter_remark_reply TEXT NULL",
        "ALTER TABLE teacher_profiles ADD COLUMN letter_remark_at DATETIME NULL",
    ]:
        try:
            db.execute(_text(stmt)); db.commit()
        except Exception:
            db.rollback()
    _V90_READY = True


@router.post("/payout/letter-remark")
def payout_letter_remark(payload: dict, db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    """Letter padhne ke baad accept karne se PEHLE teacher apna doubt bhejta hai.
    Admin Approvals me check karke reply/resolve karta hai — tab teacher accept kare."""
    _ensure_v90(db)
    tp = get_teacher_profile(current_user, db)
    remark = (payload.get("remark") or "").strip()
    if len(remark) < 5:
        raise HTTPException(status_code=400, detail="Please describe your question in a little more detail (minimum 5 characters).")
    if tp.letter_remark_status == "pending":
        raise HTTPException(status_code=400, detail="Your previous remark is still pending with the admin — please wait for the reply.")
    tp.letter_remark = remark
    tp.letter_remark_status = "pending"
    tp.letter_remark_reply = None
    tp.letter_remark_at = _ist_now()
    for adm in db.query(User).filter(User.role == "admin").all():
        db.add(Notification(
            user_id=adm.id,
            title="Appointment Letter Remark",
            message=f"{current_user.name} has sent a remark on the appointment letter. Please review and reply in the Approvals section.",
            notif_type="letter_remark"))
    db.commit()
    return {"message": "Remark sent to the admin — you will be notified as soon as they reply.", **_payout_status(tp)}

# ===== PAYOUT =====
@router.get("/payout")
def my_payout(month: str = "", db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    tp = get_teacher_profile(current_user, db)
    p = compute_payout(db, tp.id, month)
    if not p:
        return {"exists": False}
    p["exists"] = True
    p["teacher_name"] = current_user.name
    return p

@router.get("/payout-tasks")
def my_payout_tasks(month: str = "", db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    """Teacher ke manual-category tasks (marked work) us month ke liye."""
    tp = get_teacher_profile(current_user, db)
    perf = compute_performance(db, tp.id, month)
    return {"tasks": perf["tasks"], "categories": [
        {"key": c["key"], "label": c["label"], "source": c["source"], "target": c["target"]}
        for c in perf["categories"] if c["source"] == "manual" and c["target"] > 0]}

@router.post("/payout-task")
def mark_payout_task(payload: dict = Body(...), db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    """Teacher off-portal kaam (YouTube video, Short, Live session...) done mark
    karta hai. Admin approve karega tab count hoga. done_date us din ka jab kaam
    HUA - same month me hua to count, next month me hua to 'delayed' (policy)."""
    from models import PayoutTask, PayoutTemplate
    tp = get_teacher_profile(current_user, db)
    mk = (payload.get("month") or "").strip() or _ist_now().strftime("%Y-%m")
    if mk < PAYOUT_PERF_START:
        raise HTTPException(400, "Performance payout starts from %s" % PAYOUT_PERF_START)
    key = (payload.get("key") or "").strip()
    tpl = db.query(PayoutTemplate).filter(
        PayoutTemplate.teacher_id == tp.id, PayoutTemplate.key == key,
        PayoutTemplate.source == "manual").first()
    if not tpl or (tpl.target or 0) <= 0:
        raise HTTPException(400, "This category is not in your monthly target")
    title = (payload.get("title") or "").strip()
    if not title:
        raise HTTPException(400, "Kaam ka naam likhna zaroori hai")
    dd = None
    if payload.get("done_date"):
        try:
            dd = datetime.strptime(str(payload["done_date"])[:10], "%Y-%m-%d").date()
        except Exception:
            raise HTTPException(400, "Date format galat hai")
    t = PayoutTask(teacher_id=tp.id, month=mk, key=key, title=title[:200],
                   status="pending", done_date=dd, note=(payload.get("note") or "")[:300])
    db.add(t); db.commit()
    return {"message": "Marked! It will count once the admin approves it.", "id": t.id}

@router.delete("/payout-task/{tid}")
def delete_payout_task(tid: int, db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    from models import PayoutTask
    tp = get_teacher_profile(current_user, db)
    t = db.query(PayoutTask).filter(PayoutTask.id == tid, PayoutTask.teacher_id == tp.id).first()
    if not t:
        raise HTTPException(404, "Task not found")
    if t.status == "approved":
        raise HTTPException(400, "An approved task cannot be deleted — please contact the admin")
    db.delete(t); db.commit()
    return {"message": "Task removed"}

# ===== TEACHER: CHANGE CLASS SLOT (subject ka time — aage ki saari classes) =====
def _et14_pairs(action, payload):
    # Check actual imported rows at commit, never trust the proposed subject list.
    fields = payload.get("subjects") if action == "import" else [payload]
    if not isinstance(fields, list) or not fields:
        raise HTTPException(400, "Select a subject and class.")
    pairs = set()
    for spec in fields:
        if not (isinstance(spec, dict) and isinstance(spec.get("subject"), str)
                and isinstance(spec.get("class_name"), str)):
            raise HTTPException(400, "Select a valid subject and class.")
        name, grade = spec["subject"].strip(), spec["class_name"].strip()
        if not _subj_norm(name):
            raise HTTPException(400, "Choose a subject.")
        pairs.add((name, grade))
    return sorted(pairs)


def _et14_series(db, tp, action, payload, *, lock=False):
    """Construct the chooser from active schedules, independent of the plan currently displayed.
    A slot change can move only the overlapping lessons. New classes require evidence
    of an existing shared lesson for each selected subject/class pair."""
    from collections import Counter, defaultdict
    from models import TimetableEntry as T
    from sqlalchemy import or_
    if action not in ("slot", "add", "crash", "extra", "import"):
        raise HTTPException(400, "Unknown timetable action.")
    source = _tt_batch_id(payload.get("batch_id"))
    pairs = _et14_pairs(action, payload)
    wanted = {(_subj_norm(s), c) for s, c in pairs}
    grades = sorted({c for _, c in pairs})
    filters = [T.archive_gen_id.is_(None), or_(T.teacher_id == tp.id, T.teacher_id.is_(None)),
               or_(T.status == "approved", T.status == "", T.status.is_(None)),
               T.batch_id.isnot(None) if source is not None else T.batch_id.is_(None)]
    if action == "slot":
        filters += [T.entry_date >= _ist_now().date(), T.completed.isnot(True)]
    else:
        filters.append(func.trim(func.coalesce(T.class_name, "")).in_(grades))
    names = _subj_scope_for(db, T, [s for s, _ in pairs], *filters)
    query = (db.query(T).options(defer(T.shift_plan)).filter(*filters, T.subject.in_(list(names)),
              T.linked_test_id.is_(None), T.entry_type.in_(("chapter", "lecture"))).order_by(T.id))
    if lock:
        query = query.populate_existing().with_for_update()
    # Read the session, activity and name together. Session metadata is part of the
    # snapshot. A session restart or retarget between preview and save invalidates it.
    rows = query.all()
    bids = sorted({r.batch_id for r in rows if r.batch_id is not None})
    today = ist_today()
    batches = {i: b for i, b in _et14_batch_rows(db, bids, lock).items()
               if _catalog43.mode(b) == "live" and (not b.end_date or b.end_date >= today)}

    def pair(e):
        return (_subj_norm(e.subject), (e.class_name or "").strip())

    def lesson(e):
        # Do not infer associations from a bare day number or repeated course name.
        part = (e.part or "").strip().casefold()
        ch = (e.chapter or "").strip().casefold()
        time = (clock_display(e.time_text) or "").strip().casefold()
        if not (e.entry_date and time and (ch or re.fullmatch(r"day\s*\d+", part))):
            return None
        mode = (batches[e.batch_id].report_mode or "regular").strip().lower() if e.batch_id else ""
        # An identical regular lesson can be shared across grades. Day numbers
        # and crash-course schedules always stay in their original class.
        grade = (e.class_name or "").strip()
        if action == "slot" and mode == "regular" and not re.fullmatch(r"day\s*\d+", part):
            grade = None
        return ((e.subject or "").casefold(), grade, e.teacher_id, e.entry_date, time, ch, part, mode)

    grouped = defaultdict(list)
    for row in rows:
        if (action != "slot" or row.batch_id == source) and pair(row) not in wanted:
            continue
        if not _can_delete_schedule(tp, row) or _tt_is_test_entry(row):
            continue
        if action == "crash" and not re.fullmatch(r"day\s*\d+", (row.part or "").strip(), re.I):
            continue
        b = batches.get(row.batch_id)
        if row.batch_id is not None and (not b or (row.entry_date and
                ((b.start_date and row.entry_date < b.start_date) or (b.end_date and row.entry_date > b.end_date)))):
            continue
        grouped[row.batch_id].append(row)
    anchors = grouped.pop(source, [])
    if not anchors or {pair(e) for e in anchors} != wanted:
        if action == "slot":
            raise HTTPException(409, "No upcoming classes available for this subject and batch.")
        return {"batches": [], "snapshot": ""}, {}
    base = Counter(lesson(e) for e in anchors)
    matches = {source: anchors}
    for bid, candidates in grouped.items():
        counts = Counter(lesson(e) for e in candidates)
        shared = [e for e in candidates if (key := lesson(e)) and counts[key] == base[key] == 1]
        if shared and (action == "slot" or {pair(e) for e in shared} == wanted):
            matches[bid] = shared
    choices, groups, sessions = [], {}, []
    for bid, scope in matches.items():
        first = scope[0]
        b = batches.get(bid)
        choices.append({"id": first.id, "batch_id": bid, "is_this": bid == source,
                        "batch": (b.name or "Batch") if b else "Global",
                        "session": (b.session or "") if b else "",
                        "class_name": " · ".join(sorted({(e.class_name or "").strip() for e in scope})),
                        "count": len(scope)})
        groups[first.id] = scope
        if b:
            sessions.append(list(b))
    stamp = _et14_snapshot(action, [e for scope in groups.values() for e in scope],
                           extra=[tp.id, source, pairs, sessions])
    return {"batches": choices, "snapshot": stamp}, groups


@router.post("/timetable-targets")
def teacher_timetable_targets(payload: dict, db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    tp = get_teacher_profile(current_user, db)
    return _et14_series(db, tp, payload.get("action"), payload)[0]


def _et14_series_selected(db, tp, action, payload):
    selection = payload.get("batch_selection")
    ids = selection.get("entry_ids") if isinstance(selection, dict) else None
    if (not isinstance(ids, list) or not ids or len(ids) > 500 or any(type(i) is not int or i <= 0 for i in ids)
            or len(set(ids)) != len(ids)):
        raise HTTPException(400, "Review the selected batches.")
    preview, groups = _et14_series(db, tp, action, payload, lock=True)
    if (not groups or selection.get("snapshot") != preview["snapshot"] or next(iter(groups)) not in ids
            or not set(ids).issubset(groups)):
        raise HTTPException(409, "The timetable or batch list changed. Refresh and review your selection.")
    return [rows for key, rows in groups.items() if key in ids]


def _et14_date_guard(db, bids, dates):
    """A moved or newly added entry must belong to each selected run of the batch."""
    from models import Batch
    ids = {bid for bid in bids if bid is not None}
    days = [d for d in dates if d]
    if not ids or not days:
        return
    earliest, latest = min(days), max(days)
    batches = (db.query(Batch.id, Batch.start_date, Batch.end_date)
               .filter(Batch.id.in_(ids)).order_by(Batch.id).with_for_update().all())
    if len(batches) != len(ids):
        raise HTTPException(409, "A selected batch is no longer available.")
    for batch in batches:
        if (batch.start_date and earliest < batch.start_date) or (batch.end_date and latest > batch.end_date):
            raise HTTPException(409, f"The date is outside batch #{batch.id}. Check the date or deselect this batch.")


def _et14_create_batches(db, tp, action, payload, dates):
    groups = _et14_series_selected(db, tp, action, payload)
    bids = [scope[0].batch_id for scope in groups]
    _et14_date_guard(db, bids, dates)
    return bids


def _et14_schedule_conflicts(db, tp, rows, time_text, new_date=None):
    """Reject overlapping moves within the selected plan before staging writes.
    Cross-batch copies may legitimately share a physical lesson."""
    from models import TimetableEntry as T
    from sqlalchemy import or_
    minutes = _parse_hhmm(time_text)
    if minutes is None or not (0 <= minutes < 1440):
        raise HTTPException(400, "Choose a valid class time.")
    target = {(e.batch_id, new_date or e.entry_date) for e in rows}
    if len(target) != len(rows):
        raise HTTPException(409, "This would move two classes in a batch to the same slot.")
    days = {d for _, d in target if d}
    if not days:
        return
    query = db.query(T.id, T.batch_id, T.entry_date, T.time_text).filter(
        or_(T.teacher_id == tp.id, T.teacher_id.is_(None)),
        T.entry_date.in_(sorted(days)), T.archive_gen_id.is_(None),
        or_(T.status.is_(None), T.status.in_(("", "approved"))),
        T.batch_id.is_(None) if rows[0].batch_id is None else T.batch_id.in_({b for b, _ in target}))
    own = {e.id for e in rows}
    for e in query.order_by(T.id).with_for_update():
        if e.id not in own and (e.batch_id, e.entry_date) in target and _parse_hhmm(e.time_text) == minutes:
            raise HTTPException(409, f"Another class already uses this time on {e.entry_date}. Choose a different slot.")



@router.post("/change-slot")
def change_slot(payload: dict, db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    """Change upcoming class times in the reviewed scopes. Old forms stay in one batch."""
    tp = get_teacher_profile(current_user, db)
    from models import TimetableEntry, User, UserRole
    subject = (payload.get("subject") or "").strip()
    new_time = clock_input(payload.get("new_time"))
    if not subject:
        raise HTTPException(status_code=400, detail="Subject is required")
    if not new_time or len(new_time) > 20:
        raise HTTPException(status_code=400, detail="Please enter a valid time, e.g. 9:30 AM")
    today = _ist_now().date()
    bid = _tt_batch_id(payload.get("batch_id"))
    cls = payload.get("class_name")
    if "batch_selection" in payload:
        groups = _et14_series_selected(db, tp, "slot", payload)
        entries = [row for scope in groups for row in scope]
        _et14_schedule_conflicts(db, tp, entries, new_time)
    else:
        q = _tt_subject_query(db, tp, subject, payload.get("batch_id"), cls)
        rows = q.filter(TimetableEntry.entry_date >= today,
                        TimetableEntry.completed.isnot(True)).with_for_update().all()
        entries = [row for row in rows if _can_delete_schedule(tp, row)
                   and not row.linked_test_id and not row.mirror_of_id and not _tt_is_test_entry(row)]
    if not entries:
        raise HTTPException(status_code=400, detail="No upcoming classes found for this subject")
    old_times = sorted({clock_display(e.time_text) for e in entries if e.time_text}, key=clock_sort)
    for e in entries:
        e.time_text = new_time
    eff = today.strftime("%d %b")
    old_str = f" (earlier {', '.join(old_times)})" if old_times else ""
    s_title = "Class Timing Changed"
    s_msg = f"{subject} classes will now start at {new_time} effective {eff}{old_str}. Your timetable has been updated."
    dest = {e.batch_id for e in entries}
    if "batch_selection" in payload:
        s_msg = f"Your selected {subject} classes will start at {new_time}. Check your timetable for the updated dates."
    recipients = {(e.batch_id, e.class_name) for e in entries}
    targets = {uid for target, grade in recipients for uid in _tt_student_users(db, subject, target, grade)}
    for uid in targets:
        notify(db, uid, s_title, s_msg, "timetable")
    a_msg = f"{current_user.name} moved {subject} to {new_time}{old_str}. {len(entries)} upcoming classes updated from {eff}."
    for admin in db.query(User).filter(User.role == UserRole.admin, User.is_active == True).all():
        notify(db, admin.id, "Slot Changed - " + subject, a_msg, "timetable")
    db.commit()
    return {"updated": len(entries), "batches": len(dest), "students_notified": len(targets), "new_time": new_time}


# ---------- test editing / status flow (portal v2) ----------
@router.patch("/exam/{exam_id}")
def update_exam(exam_id: int, payload: dict = Body(...), db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    """Edit a test. Metadata is always updated; questions are fully replaced
    only when a non-empty "questions" list is sent."""
    _ensure_exam_columns(db)
    tp = get_teacher_profile(current_user, db)
    _see = _teacher_sees_students(tp, db)
    ex = db.query(Exam).filter(Exam.id == exam_id, Exam.teacher_id == tp.id, Exam.archive_gen_id.is_(None)).with_for_update().first()
    original_batch = ex.batch_id if ex else None
    if not ex:
        raise HTTPException(404, "Test not found")
    for f in ("title", "subject", "chapter", "medium", "test_type"):
        if payload.get(f) is not None:
            setattr(ex, f, payload.get(f))
    if payload.get("class_name") is not None:
        ex.class_name = (payload.get("class_name") or "").strip()
    if payload.get("duration_min") is not None:
        ex.duration_min = _parse_dur(payload.get("duration_min"))
    if "scheduled_at" in payload:
        ex.scheduled_at = _exam_parse_dt(payload.get("scheduled_at"))
    _ep.set_mode(db, ex, payload.get("schedule_mode"))
    if "batch_id" in payload:                                   # edit pe batch re-target
        _bv = payload.get("batch_id")
        try:
            ex.batch_id = int(_bv) if _bv not in (None, "", 0, "0") else None
        except Exception:
            ex.batch_id = None
    qs = payload.get("questions")
    if isinstance(qs, list) and qs:
        ttype = ex.test_type or "subjective"
        db.query(ExamQuestion).filter(ExamQuestion.exam_id == exam_id).delete()
        total = 0
        for i, q in enumerate(qs, start=1):
            try:
                mm = int(q.get("max_marks", 1) or 1)
            except Exception:
                mm = 1
            total += mm
            co = q.get("correct_option")
            opts_hi = q.get("options_hi") if ttype == "mcq" else None
            db.add(ExamQuestion(exam_id=ex.id, q_no=i,
                   question_text=q.get("question_text", ""),
                   max_marks=mm,
                   model_answer=q.get("model_answer"),
                   options=q.get("options") if ttype == "mcq" else None,
                   correct_option=(str(co) if co not in (None, "") else None),
                   image_b64=_r2img(q.get("image_b64")),
                   question_text_hi=(q.get("question_text_hi") or None),
                   model_answer_hi=(q.get("model_answer_hi") or None),
                   options_hi=(opts_hi if opts_hi else None),
                   model_answer_image=_r2img(q.get("model_answer_image")),
                   alt_image_b64=_r2img(q.get("alt_image_b64")),
                   explanation=(q.get("explanation") or None),
                   explanation_hi=(q.get("explanation_hi") or None)))
        ex.total_marks = total
    if "tt_connect" in payload or original_batch != ex.batch_id:
        ids = payload.get("tt_slot_id") if payload.get("tt_connect") else []
        _set_exam_slots(db, tp, {ex.batch_id: ex}, ids, editing=True, previous_batch=original_batch)
    db.commit()
    return {"id": ex.id, "title": ex.title, "total_marks": ex.total_marks,
            "scheduled_at": ex.scheduled_at.isoformat() if getattr(ex, "scheduled_at", None) else None}


@router.post("/exam/{exam_id}/link-timetable")
def link_exam_timetable(exam_id: int, payload: dict = Body(...), db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    """Link or unlink this test in its own batch only."""
    tp = get_teacher_profile(current_user, db)
    ex = db.query(Exam).filter(Exam.id == exam_id, Exam.teacher_id == tp.id,
                               Exam.archive_gen_id.is_(None)).with_for_update().first()
    if not ex:
        raise HTTPException(404, "Test not found")
    connect = bool(payload.get("connect"))
    n = _set_exam_slots(db, tp, {ex.batch_id: ex}, payload.get("slot_id") if connect else [],
                        editing=True, previous_batch=ex.batch_id)
    db.commit()
    return {"status": "linked" if connect else "unlinked", "entries": n}


@router.delete("/exam/{exam_id}")
def delete_exam(exam_id: int, db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    """Soft-delete a test (keeps attempts/marks, hides it everywhere)."""
    _ensure_exam_columns(db)
    tp = get_teacher_profile(current_user, db)
    _see = _teacher_sees_students(tp, db)
    ex = db.query(Exam).filter(Exam.id == exam_id, Exam.teacher_id == tp.id).first()
    if not ex:
        raise HTTPException(404, "Test not found")
    ex.is_active = False
    db.commit()
    return {"status": "deleted", "id": exam_id}


@router.get("/tests/deleted")
def list_deleted_exams(db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    """Teacher ke recently-deleted (soft-deleted) tests — restore ke liye list."""
    _ensure_exam_columns(db)
    tp = get_teacher_profile(current_user, db)
    rows = db.query(Exam).filter(
        Exam.teacher_id == tp.id, Exam.is_active == False
    ).order_by(Exam.created_at.desc()).all()
    out = []
    for ex in rows:
        try:
            subs = db.query(ExamAttempt).filter(ExamAttempt.exam_id == ex.id).count()
        except Exception:
            subs = 0
        out.append({
            "id": ex.id,
            "title": ex.title or "Untitled test",
            "subject": ex.subject or "",
            "class_name": ex.class_name or "",
            "chapter": ex.chapter or "",
            "total_marks": ex.total_marks or 0,
            "test_type": ex.test_type or "",
            "attempts": subs,
            "public_enabled": bool(getattr(ex, "public_enabled", False)),
            "public_link": (("/t/" + ex.public_token) if getattr(ex, "public_token", None) else ""),
            "created_at": ist_iso(ex.created_at) if getattr(ex, "created_at", None) else "",
        })
    return {"deleted": out}


@router.post("/exam/{exam_id}/restore")
def restore_exam(exam_id: int, db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    """Restore a soft-deleted test. Brings it back everywhere — the teacher, student and
    admin lists and the public result link (/t/<token>) — with every attempt and mark intact,
    because delete only hid it (is_active=False)."""
    _ensure_exam_columns(db)
    tp = get_teacher_profile(current_user, db)
    ex = db.query(Exam).filter(Exam.id == exam_id, Exam.teacher_id == tp.id).first()
    if not ex:
        raise HTTPException(404, "Test not found")
    ex.is_active = True
    db.commit()
    return {"status": "restored", "id": exam_id, "title": ex.title or ""}


@router.post("/attempt/{attempt_id}/marking")
def attempt_marking(attempt_id: int, db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    """Flip an attempt from 'checking soon' to 'being checked by teacher'."""
    _ensure_exam_columns(db)
    tp = get_teacher_profile(current_user, db)
    att = (db.query(ExamAttempt.id, ExamAttempt.status).join(Exam, Exam.id == ExamAttempt.exam_id)
           .filter(ExamAttempt.id == attempt_id, Exam.teacher_id == tp.id).first())
    if not att:
        raise HTTPException(404, "Submission not found in your tests.")
    if att.status == "grading":
        _mark_viewed(db, att.id)
        return {"status": db.query(ExamAttempt.status).filter_by(id=att.id).scalar()}
    return {"status": att.status}


# ---------------------------------------------------------------------------
# Teacher ranking - podium board fed by real activity
# ---------------------------------------------------------------------------
# Reports, DPPs, class notes, tests, doubts and attendance all count toward a
# teacher's rank. Scores are normalised against the best teacher in each
# metric so the board stays meaningful as activity grows.

# ---------------------------------------------------------------------------
# TEACHER RANKING v2 — quality/target based (NOT "counting against the best")
# ---------------------------------------------------------------------------
# Owner ki soch (kyun redesign):
#  - DPP: jitne chapters teacher ke syllabus me hain, un sab me 1-1 DPP dena
#    zaroori — score = coverage %. 8 chapter wala 8 DPP = 100%, 18 wala 18 = 100%.
#  - Test: same coverage soch (kitne chapters me test diya).
#  - Class/Lecture: on-time class = full, delayed = aadha. Sirf count nahi.
#  - Attendance: PRESENT DAYS se (hours se nahi — har teacher ke hours alag).
#  - Doubts: koi doubt aaya hi nahi to FULL. Sirf UNRESOLVED doubt se kam hota
#    hai; resolve karte hi wapas full. (Teacher ko lagta tha "doubt aaya nahi
#    to score kyun kam" — ye us ko theek karta hai.)
#  - Tasks/Projects (production team): on-time delivery = up, delayed = down;
#    teacher khud task propose kare aur approve ho to bonus (self-drive).
# Har part apne aap me 0-100 hai (absolute), best ke against normalise NAHI hota.

TEACHER_RANK_WEIGHTS = {
    "dpp": 0.25, "test": 0.15, "lectures": 0.20,
    "attendance": 0.10, "doubts": 0.15, "tasks": 0.15,
}


def _tr_doubt(received, pending):
    """PENALTY-ONLY: sirf pending (unresolved) doubts ghatate hain. Koi pending
    nahi (ya doubt aaya hi nahi) -> None = score me count nahi (display 'All clear')."""
    if pending <= 0 or received <= 0:
        return None
    return round(max(0, received - pending) / received * 100, 1)


def _tr_lectures(ontime, delayed):
    """SIRF scheduled + reported classes: on-time full, delayed aadha. Koi reported
    scheduled class nahi -> None (N/A). Recorded/bina-report class 100% nahi banti."""
    done = ontime + delayed
    if done <= 0:
        return None
    return round((ontime * 1.0 + delayed * 0.5) / done * 100, 1)


def _tr_present(present_days, window_days):
    """Present DAYS ke hisaab se (hours se nahi). ~5 working days/week expected."""
    expected = max(1, round(window_days * 5 / 7))
    return round(min(present_days, expected) / expected * 100, 1)


def _tr_task(ontime, delayed, proposed_ok, assigned):
    """Koi task assign hi nahi -> None (N/A). Warna on-time rate + self-proposed bonus."""
    if assigned <= 0:
        return None
    done = ontime + delayed
    base = (ontime / done * 100) if done > 0 else 0.0
    bonus = min(proposed_ok * 5, 20)
    return round(min(base + bonus, 100), 1)


def _tr_coverage(covered, total):
    """chapters_with_content / total_PE_chapters. 0 diya -> 0% (kabhi free 100 nahi).
    Syllabus mapped nahi (total 0) -> count-based: ~8 chapters full credit."""
    denom = total if total > 0 else 8
    return round(min(covered, denom) / denom * 100, 1)


def _tr_score(parts):
    """None (N/A) categories EXCLUDE + baaki weights renormalise. DPP/test/attendance
    hamesha count (0 bhi) isliye score kabhi undefined nahi. Kuch na karne pe score
    apne aap kam ho jaata hai — koi free 100 nahi."""
    acc = tot = 0.0
    for k, w in TEACHER_RANK_WEIGHTS.items():
        v = parts.get(k)
        if v is None:
            continue
        acc += v * (w * 100)
        tot += (w * 100)
    return round(acc / tot, 1) if tot > 0 else 0.0


def _tr_teacher_pe_and_coverage(db, tp, syllabus_cache, dpp_ch, test_ch):
    """(total_PE_chapters, dpp_covered, test_covered) — teacher ke subjects ke
    verified syllabus PE chapters vs jinme DPP/Test diya. Sab defensive."""
    # teacher ke (subject, class) jode
    pairs = []
    for sc in (getattr(tp, "subject_classes", None) or []):
        try:
            s = (sc.get("subject") or "").strip()
            c = (sc.get("class") or sc.get("class_name") or "").strip()
            if s:
                pairs.append((s, c))
        except Exception:
            continue
    if not pairs:
        for s in (tp.subjects or []):
            if str(s).strip():
                pairs.append((str(s).strip(), ""))
    total_pe = 0
    try:
        import syllabus_routes as _sr
        import syllabus_data as _sd
        _sr._ensure_syllabus(db)
        seen_subj = set()
        for s, c in pairs:
            key = s.strip().lower()
            if key in seen_subj:
                continue
            cands = []
            cl = _sr.class_level_from_name(c) if c else None
            cands = [cl] if cl else ["12", "10"]
            for cc in cands:
                try:
                    if (cc, key) not in syllabus_cache:
                        code = _sr.subject_code_for_name(db, cc, s)
                        syllabus_cache[cc, key] = _sr.get_subject(db, cc, code) if code else None
                    subj = syllabus_cache[cc, key]
                except Exception:
                    subj = None
                if subj and subj.get("status") == "ready":
                    try:
                        pe = [r for r in _sd.flatten(subj) if r.get("kind") == "PE"]
                        total_pe += len(pe)
                        seen_subj.add(key)
                    except Exception:
                        pass
                    break
    except Exception:
        total_pe = 0
    return total_pe, len(dpp_ch), len(test_ch)


def _teacher_rank_rows(db, days=90):
    """Read activity by source, keeping the same windows and teacher scoring rules."""
    from collections import defaultdict
    from models import TeacherWorkPolicy, DppPack, TimetableEntry, VideoTask
    from sqlalchemy import case

    since = datetime.utcnow() - timedelta(days=days)
    profiles = (db.query(TeacherProfile.id, TeacherProfile.subjects, TeacherProfile.subject_classes,
                         TeacherProfile.batch, User.name, User.user_id)
                .join(User, User.id == TeacherProfile.user_id).all())
    if not profiles:
        return []
    disabled_ids = {tid for tid, in db.query(TeacherWorkPolicy.teacher_id)
                    .filter(TeacherWorkPolicy.disabled == True)}
    # Deduplicate normalized chapters across both generations of DPP records.
    dpps, exams = defaultdict(set), defaultdict(set)
    sources = (
        (dpps, db.query(DppPack.teacher_id, DppPack.subject, DppPack.chapter)
                 .filter(DppPack.created_at >= since)),
        (dpps, db.query(DPP.teacher_id, DPP.subject, DPP.reference)
                 .filter(DPP.is_active == True, DPP.created_at >= since)),
        (exams, db.query(Exam.teacher_id, Exam.subject, Exam.chapter)
                  .filter(Exam.created_at >= since)),
    )
    for bucket, query in sources:
        for tid, subject, chapter in query.yield_per(500):
            ch = (chapter or "").strip().lower()
            if bucket is exams:
                ch = re.sub(r"\s*\u27e6s:[^\u27e7]*\u27e7\s*", "", ch).strip()
            if ch:
                bucket[tid].add(((subject or "").strip().lower(), ch))

    # The date filter excludes NULL dates. Only linked timetable rows count
    # towards delivery, but unlinked active lectures still count as attendance.
    lectures = (db.query(Lecture.teacher_id, func.count(Lecture.id),
                         func.sum(case((Lecture.lecture_date > TimetableEntry.entry_date, 1), else_=0)))
                .join(TimetableEntry, TimetableEntry.id == Lecture.timetable_entry_id)
                .filter(Lecture.lecture_date >= since.date(), TimetableEntry.entry_date.isnot(None))
                .group_by(Lecture.teacher_id))
    delivered = {tid: (n-int(late), int(late)) for tid, n, late in lectures}
    punches = dict(db.query(TeacherAttendance.teacher_id, func.count(func.distinct(TeacherAttendance.att_date)))
                   .filter(TeacherAttendance.att_date >= since.date(), TeacherAttendance.punch_in.isnot(None))
                   .group_by(TeacherAttendance.teacher_id).all())
    reports = {}
    if disabled_ids:
        reports = dict(db.query(Lecture.teacher_id, func.count(func.distinct(Lecture.lecture_date)))
                       .filter(Lecture.teacher_id.in_(disabled_ids), Lecture.is_active == True,
                               Lecture.lecture_date >= since.date()).group_by(Lecture.teacher_id).all())

    doubts = (db.query(Doubt.teacher_id, func.count(Doubt.id),
                       func.sum(case((Doubt.status == DoubtStatus.pending, 1), else_=0)))
              .filter(Doubt.assigned_to_admin == False, Doubt.created_at >= since)
              .group_by(Doubt.teacher_id))
    counts = {tid: (total, int(pending)) for tid, total, pending in doubts}

    # Task credit historically includes the full history, independent of days.
    # Keep Python's exact string comparisons across databases with different collations.
    tasks = defaultdict(lambda: [0, 0, 0, 0])
    for t in db.query(VideoTask.teacher_id, VideoTask.proposal_ok, VideoTask.submitted_at,
                      VideoTask.on_time, VideoTask.proposed_by).yield_per(500):
        stats = tasks[t.teacher_id]
        if (t.proposal_ok or "") != "pending":
            stats[3] += 1
        if t.submitted_at and t.on_time is True:
            stats[0] += 1
        elif t.submitted_at and t.on_time is False:
            stats[1] += 1
        if t.proposal_ok == "approved" and str(t.proposed_by or "").lower() not in ("admin", "system", ""):
            stats[2] += 1

    rows = []
    syllabus_cache = {}
    for tp in profiles:
        total_pe, dpp_cov_n, test_cov_n = _tr_teacher_pe_and_coverage(
            db, tp, syllabus_cache, dpps[tp.id], exams[tp.id])
        dpp_cov = _tr_coverage(dpp_cov_n, total_pe)
        test_cov = _tr_coverage(test_cov_n, total_pe)
        ontime, delayed = delivered.get(tp.id, (0, 0))
        lec_score = _tr_lectures(ontime, delayed)
        att_src = "reports" if tp.id in disabled_ids else "punch"
        present = (reports if tp.id in disabled_ids else punches).get(tp.id, 0)
        att_score = _tr_present(present, days)
        received, pending = counts.get(tp.id, (0, 0))
        doubt_score = _tr_doubt(received, pending)
        doubt_display = 100 if pending <= 0 else (doubt_score if doubt_score is not None else 0)
        t_ontime, t_delayed, t_proposed_ok, t_assigned = tasks[tp.id]
        task_score = _tr_task(t_ontime, t_delayed, t_proposed_ok, t_assigned)

        parts = {"dpp": dpp_cov, "test": test_cov, "lectures": lec_score,
                 "attendance": att_score, "doubts": doubt_score, "tasks": task_score}
        rows.append({
            "teacher_id": tp.id, "name": tp.name or "", "user_id": tp.user_id or "",
            "photo": "",
            "subjects": tp.subjects or [], "batch": tp.batch or "",
            "attendance_source": att_src,
            "score": _tr_score(parts),
            # display metrics: % (0-100) except present-days (count). None -> UI shows "—".
            "metrics": {
                "dpp_cov": dpp_cov, "test_cov": test_cov,
                "lectures": lec_score, "attendance": present,
                "doubts": doubt_display, "tasks": task_score,
            },
            "detail": {
                "dpp_covered": dpp_cov_n, "test_covered": test_cov_n,
                "chapters_total": total_pe, "coverage_mapped": total_pe > 0,
                "lectures_ontime": ontime, "lectures_delayed": delayed,
                "present_days": present,
                "doubts_received": received, "doubts_pending": pending,
                "tasks_ontime": t_ontime, "tasks_delayed": t_delayed,
                "tasks_assigned": t_assigned, "tasks_proposed_ok": t_proposed_ok,
            },
        })
    rows.sort(key=lambda r: (-r["score"], r["name"].lower()))
    for i, r in enumerate(rows, 1):
        r["rank"] = i
    return rows


@router.get("/rankings")
def teacher_rankings(days: int = 90, db: Session = Depends(get_db),
                     _admin=Depends(get_admin)):
    """Admin board: every teacher ranked by activity (podium UI)."""
    days = max(7, min(int(days or 90), 365))
    from video_tasks import vt_task_rank_rows
    return {"days": days, "results": _teacher_rank_rows(db, days),
            "weights": TEACHER_RANK_WEIGHTS,
            "task_ranking": vt_task_rank_rows(db)}


@router.get("/my-rank")
def teacher_my_rank(days: int = 90, db: Session = Depends(get_db),
                    current_user=Depends(get_teacher), summary: bool = False):
    """The logged-in teacher's own position on the board."""
    days = max(7, min(int(days or 90), 365))
    tp = _teacher_report_profile(db, current_user)
    rows = _teacher_rank_rows(db, days)
    mine = next((r for r in rows if r["teacher_id"] == tp.id), None)
    # full board bhi bhejo — teacher apne Performance page par podium + list dekhe
    # aur kisi bhi rank par click karke comparison + suggestions paaye
    if summary:
        return {"days": days, "total": len(rows),
                "me": {"rank": mine["rank"], "score": mine["score"]} if mine else None}
    from video_tasks import vt_task_rank_rows
    return {"days": days, "total": len(rows), "me": mine, "results": rows,
            "weights": TEACHER_RANK_WEIGHTS,
            "task_ranking": vt_task_rank_rows(db),
            "top3": [{k: r[k] for k in ("rank", "name", "score", "photo")} for r in rows[:3]]}


# =====================================================================
# DEDUCTION REVIEW — teacher side (spec V3): apni deductions dekho + Raise Issue
# =====================================================================
def _finalized_deductions_total(db, teacher_id, month):
    """Us teacher + month ki FINALIZED deductions ka total (payout se ghatane ke liye)."""
    from models import DeductionReview
    mk = (month or "").strip() or datetime.now().strftime("%Y-%m")
    try:
        rows = (db.query(DeductionReview)
                .filter(DeductionReview.teacher_id == teacher_id,
                        DeductionReview.month == mk,
                        DeductionReview.status == "finalized")
                .all())
        return sum(int(d.final_amount or 0) for d in rows)
    except Exception:
        return 0


def _tded_out(d):
    return {
        "id": d.id, "month": d.month, "category": d.category,
        "amount": d.amount, "final_amount": d.final_amount,
        "reason": d.reason or "", "status": d.status,
        "issue_text": d.issue_text or "", "admin_response": d.admin_response or "",
        "created_at": d.created_at.strftime("%d %b %Y, %I:%M %p") if d.created_at else "",
        "resolved_at": d.resolved_at.strftime("%d %b %Y, %I:%M %p") if d.resolved_at else "",
    }


@router.get("/deductions")
def teacher_deductions(month: str = "", db: Session = Depends(get_db),
                       current_user=Depends(get_teacher)):
    """Teacher: apni deductions (reviewing / issue_raised / finalized / rejected)."""
    from models import DeductionReview
    tp = _teacher_report_profile(db, current_user)
    if not tp:
        raise HTTPException(404, "Teacher profile not found.")
    q = db.query(DeductionReview).filter(DeductionReview.teacher_id == tp.id)
    if month:
        q = q.filter(DeductionReview.month == month)
    rows = q.order_by(DeductionReview.created_at.desc()).all()
    return {"deductions": [_tded_out(d) for d in rows],
            "can_raise": sum(1 for d in rows if d.status == "reviewing")}


@router.post("/deduction/{did}/raise-issue")
def teacher_deduction_raise_issue(did: int, payload: dict = Body(...), db: Session = Depends(get_db),
                                  current_user=Depends(get_teacher)):
    """Teacher: deduction par issue raise karo (sirf 'reviewing' status me)."""
    from models import DeductionReview, PayoutAudit
    tp = get_teacher_profile(current_user, db)
    if not tp:
        raise HTTPException(404, "Teacher profile not found.")
    d = db.query(DeductionReview).filter(DeductionReview.id == did,
                                         DeductionReview.teacher_id == tp.id).first()
    if not d:
        raise HTTPException(404, "Deduction not found.")
    if d.status != "reviewing":
        raise HTTPException(400, "Issue can only be raised while the deduction is under review.")
    txt = (payload.get("issue_text") or "").strip()
    if len(txt) < 3:
        raise HTTPException(400, "Please describe your issue.")
    d.issue_text = txt[:2000]
    d.issue_at = datetime.now()
    d.status = "issue_raised"
    try:
        db.add(PayoutAudit(entity_type="deduction_review", entity_id=d.id, action="issue_raised",
                           actor_id=current_user.id, actor_role="teacher",
                           detail=("Issue: " + txt)[:1000], teacher_id=tp.id, month=d.month))
    except Exception:
        pass
    # notify admins
    try:
        from models import User, UserRole
        admins = db.query(User).filter(User.role == UserRole.admin, User.is_active == True).all()
        for a in admins:
            notify(db, a.id, "Deduction issue raised",
                   "%s raised an issue on a Rs %d deduction (%s)." % (((tp.user.name if tp.user else None) or "A teacher"), d.amount or 0, d.month),
                   "payout")
    except Exception:
        pass
    db.commit()
    return {"ok": True, "deduction": _tded_out(d)}


@router.get("/payout/lifecycle")
def teacher_payout_lifecycle(month: str = "", db: Session = Depends(get_db),
                             current_user=Depends(get_teacher)):
    """Teacher: apni salary lifecycle status (finalized/in_progress/credited/receipt_confirmed)."""
    from models import PayoutMonth
    tp = _teacher_report_profile(db, current_user)
    if not tp:
        raise HTTPException(404, "Teacher profile not found.")
    mk = (month or "").strip() or datetime.now().strftime("%Y-%m")
    rec = db.query(PayoutMonth).filter(PayoutMonth.teacher_id == tp.id,
                                       PayoutMonth.month == mk).first()
    if not rec:
        return {"status": "pending", "month": mk}
    s = rec.status
    if s == "paid":
        s = "credited"
    return {"status": s, "month": mk, "pay_ref": rec.pay_ref or "",
            "credited_at": rec.paid_at.strftime("%d %b %Y") if rec.paid_at else "",
            "receipt_confirmed_at": rec.receipt_confirmed_at.strftime("%d %b %Y") if rec.receipt_confirmed_at else ""}


@router.post("/payout/confirm-receipt")
def teacher_confirm_receipt(payload: dict = Body(...), db: Session = Depends(get_db),
                            current_user=Depends(get_teacher)):
    """Teacher: salary receive hone ki confirmation (sirf 'credited' status par)."""
    from models import PayoutMonth, PayoutAudit, User, UserRole
    tp = get_teacher_profile(current_user, db)
    if not tp:
        raise HTTPException(404, "Teacher profile not found.")
    mk = (payload.get("month") or "").strip() or datetime.now().strftime("%Y-%m")
    rec = db.query(PayoutMonth).filter(PayoutMonth.teacher_id == tp.id,
                                       PayoutMonth.month == mk).first()
    if not rec or rec.status not in ("credited", "paid"):
        raise HTTPException(400, "Receipt can be confirmed only after the salary is credited.")
    rec.status = "receipt_confirmed"
    rec.receipt_confirmed_at = datetime.now()
    try:
        db.add(PayoutAudit(entity_type="payout_month", entity_id=rec.id, action="receipt_confirmed",
                           actor_id=current_user.id, actor_role="teacher",
                           detail="Teacher confirmed receipt", teacher_id=tp.id, month=mk))
    except Exception:
        pass
    try:
        admins = db.query(User).filter(User.role == UserRole.admin, User.is_active == True).all()
        for a in admins:
            notify(db, a.id, "Salary receipt confirmed",
                   "%s confirmed receiving the payout for %s." % ((current_user.name or "A teacher"), mk), "payout")
    except Exception:
        pass
    db.commit()
    return {"ok": True, "status": rec.status}


# =====================================================================
# DYNAMIC INCENTIVE — payroll helpers (approved incentives only) + teacher view
# =====================================================================
def _incentive_settings_read(db):
    from models import AppSetting
    import json as _j
    row = db.query(AppSetting).filter(AppSetting.key == "incentive_settings").first()
    cfg = {"global_cap": 0, "stacking": "allow"}
    if row and row.value:
        try:
            cfg.update(_j.loads(row.value))
        except Exception:
            pass
    return cfg


def _incentive_teacher_total(db, teacher_id, month):
    """Us teacher+month ka EFFECTIVE approved incentive (stacking + global cap ke baad).
    Sirf approved/included/paid — pending/rejected/analytics_pending kabhi payroll me nahi."""
    from models import IncentiveLedger
    import incentive_engine as _ie
    mk = (month or "").strip() or datetime.now().strftime("%Y-%m")
    rows = db.query(IncentiveLedger).filter(
        IncentiveLedger.teacher_id == teacher_id, IncentiveLedger.period == mk,
        IncentiveLedger.status.in_(("approved", "included_in_payroll", "paid"))).all()
    rule_rewards = [(l.rule_id, int(l.final_reward or 0)) for l in rows if l.rule_id is not None]
    manual_total = sum(int(l.final_reward or 0) for l in rows if l.rule_id is None)
    cfg = _incentive_settings_read(db)
    stacked = _ie.apply_stacking(rule_rewards, cfg.get("stacking", "allow"))
    total = sum(r for _, r in stacked) + manual_total
    return _ie.apply_global_cap(total, cfg.get("global_cap", 0))


def _incentive_breakdown(db, teacher_id, month):
    from models import IncentiveLedger
    mk = (month or "").strip() or datetime.now().strftime("%Y-%m")
    rows = db.query(IncentiveLedger).filter(
        IncentiveLedger.teacher_id == teacher_id, IncentiveLedger.period == mk,
        IncentiveLedger.status.in_(("approved", "included_in_payroll", "paid"))).order_by(IncentiveLedger.id).all()
    return [{"name": l.rule_name or ("Manual Incentive" if l.is_manual else "Incentive"),
             "metric": l.metric, "metric_value": l.metric_value,
             "amount": int(l.final_reward or 0), "explain": l.explain or ""} for l in rows]


def _payout_drivers(db, tp, month):
    """Ranking metrics se pay-drivers (jo pay chala rahe hain): classes/DPP/tests/doubts/
    content — done vs target + pending. Pending items clickable redirect ke saath. Yahi
    'pay kaise ban raha hai / kam kyun hai' ko transparent + smart banata hai."""
    import perf_engine as _pe
    dt0, dt1, mkey = _pe.month_bounds(month)
    overall = 0.0
    m = {}
    try:
        detail, m = _teacher_score(db, tp, month)
        overall = float(detail.get("overall") or 0)
    except Exception:
        try:
            cfg = _pe._pc.get_perf_config(db)
            m = _pe.gather_metrics(db, tp, dt0, dt1, cfg)
        except Exception:
            m = {}
    ti = {}
    for it in m.get("target_items", []):
        ti[it.get("label")] = it

    def _pct(done, total):
        if total > 0:
            return round(100.0 * min(done, total) / total, 1)
        return 100.0 if done > 0 else 0.0

    def drv(key, label, done, total, nav, unit=""):
        done, total = int(done or 0), int(total or 0)
        return {"key": key, "label": label, "done": done, "total": total,
                "pending": max(0, total - done), "pct": _pct(done, total),
                "nav": nav, "unit": unit}

    cls_done = int(m.get("lect_ontime", 0)) + int(m.get("lect_delayed", 0))
    cls_due = int(m.get("lect_scheduled_due", 0))
    d_dec = int(m.get("doubts_decided", 0))
    d_on = int(m.get("doubts_ontime", 0))
    # TP11: SLA ghante config se (hardcoded 15 nahi) — label actual value dikhaye.
    try:
        _sla_h = int(_pe._pc.get_perf_config(db).get("doubt_sla_hours", 15))
    except Exception:
        _sla_h = 15
    drivers = [
        {"key": "classes", "label": "Classes conducted", "done": cls_done, "total": cls_due,
         "pending": max(0, cls_due - cls_done), "pct": _pct(cls_done, cls_due),
         "nav": "timetable", "unit": "class reports",
         "hint": "Submit the class report from your timetable to mark a class Done."},
        drv("dpp", "DPP chapters", (ti.get("DPP", {}) or {}).get("done", 0),
            (ti.get("DPP", {}) or {}).get("target", 0), "dpp"),
        drv("tests", "Weekly tests", m.get("tests_done", 0), m.get("tests_target", 0), "tests"),
        {"key": "doubts", "label": ("Doubts within %dh" % _sla_h), "done": d_on, "total": d_dec,
         "pending": max(0, d_dec - d_on), "pct": (_pct(d_on, d_dec) if d_dec > 0 else 100.0),
         "nav": "doubts", "unit": "doubts"},
        drv("videos", "Videos (one shot / revision)", (ti.get("Videos", {}) or {}).get("done", 0),
            (ti.get("Videos", {}) or {}).get("target", 0), "lectures"),
        drv("live", "YouTube Live", (ti.get("YouTube Live", {}) or {}).get("done", 0),
            (ti.get("YouTube Live", {}) or {}).get("target", 0), "lectures"),
        drv("shorts", "Shorts", (ti.get("Shorts", {}) or {}).get("done", 0),
            (ti.get("Shorts", {}) or {}).get("target", 0), "lectures"),
    ]
    pending = []
    cp = drivers[0]["pending"]
    if cp > 0:
        pending.append({"label": "%d class report%s pending — submit to earn the class component"
                        % (cp, "s" if cp != 1 else ""), "nav": "timetable", "count": cp})
    if drivers[1]["pending"] > 0 and drivers[1]["total"] > 0:
        n = drivers[1]["pending"]
        pending.append({"label": "DPP pending on %d chapter%s" % (n, "s" if n != 1 else ""),
                        "nav": "dpp", "count": n})
    if drivers[2]["pending"] > 0 and drivers[2]["total"] > 0:
        pending.append({"label": "Weekly tests: %d of %d done" % (drivers[2]["done"], drivers[2]["total"]),
                        "nav": "tests", "count": drivers[2]["pending"]})
    dl = max(0, d_dec - d_on)
    if dl > 0:
        pending.append({"label": "%d doubt%s crossed the 15h window" % (dl, "s" if dl != 1 else ""),
                        "nav": "doubts", "count": dl})
    for k, lbl in [("videos", "Videos"), ("live", "YouTube Live"), ("shorts", "Shorts")]:
        dd = next((x for x in drivers if x["key"] == k), None)
        if dd and dd["total"] > 0 and dd["pending"] > 0:
            pending.append({"label": "%s: %d of %d done" % (lbl, dd["done"], dd["total"]),
                            "nav": "lectures", "count": dd["pending"]})
    return {"month": mkey, "overall": round(overall, 1), "drivers": drivers, "pending": pending}


@router.get("/payout-detail")
def teacher_payout_detail(month: str = "", db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    """Teacher ko clear dikhaye: pay kis kis cheez se ban raha hai, kya pending hai (clickable)."""
    tp = get_teacher_profile(current_user, db)
    if not tp:
        raise HTTPException(404, "Teacher profile not found.")
    mk = (month or "").strip() or _ist_now().strftime("%Y-%m")
    if not re.match(r"^\d{4}-\d{2}$", mk):
        mk = _ist_now().strftime("%Y-%m")
    return _payout_drivers(db, tp, mk)


@router.get("/incentives")
def teacher_incentives(month: str = "", db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    """Teacher: apne approved incentives ka breakdown (confidential — sirf yahin dikhta hai)."""
    tp = _teacher_report_profile(db, current_user)
    if not tp:
        raise HTTPException(404, "Teacher profile not found.")
    mk = (month or "").strip() or _ist_now().strftime("%Y-%m")
    if not re.match(r"^\d{4}-\d{2}$", mk):
        mk = _ist_now().strftime("%Y-%m")
    items = _incentive_breakdown(db, tp.id, mk)
    return {"month": mk, "total": _incentive_teacher_total(db, tp.id, mk), "items": items}


# Batch actions are opt-in on the wire. A teacher reviews an exact list of
# timetable IDs. No client-provided batch name or subject grants write access.
def _et14_snapshot(action, entries, extra=None):
    import hashlib
    cols = ('id','teacher_id','batch_id','archive_gen_id','entry_type','status','entry_date',
            'time_text','class_name','subject','chapter','part','youtube_link','completed',
            'completed_at','topic_covered','mirror_of_id','linked_test_id','resched_by','created_at')
    data = [[clock_display(e.time_text) if col == 'time_text' else getattr(e, col, None)
             for col in cols] for e in sorted(entries, key=lambda e:e.id)]
    return hashlib.sha256(json.dumps([action, data, extra], default=str, sort_keys=True,
                                     separators=(',', ':')).encode()).hexdigest()


def _et14_batch_rows(db, bids, lock=False):
    from models import Batch as B
    if not bids:
        return {}
    q = db.query(B.id,B.name,B.session,B.start_date,B.end_date,B.report_mode,B.class_level,B.status,B.mode).filter(
        B.id.in_(bids), B.active.is_(True), B.archived_at.is_(None),
        func.lower(func.coalesce(B.status,'')).notin_(('completed','archived','inactive','draft'))).order_by(B.id)
    return {b.id:b for b in (q.with_for_update() if lock else q).all()}


def _et14_manual(db, tp, payload):
    # As in manual Material / Test creation the teacher can choose any active
    # course. Never silently convert an empty or stale choice to a global post.
    ids = payload.get('audience_batches')
    if (not isinstance(ids,list) or not ids or len(ids)>500 or
            any(type(n) is not int or n<=0 for n in ids) or len(set(ids))!=len(ids)):
        raise HTTPException(400, 'Select one or more distinct batches.')
    valid = _et14_batch_rows(db, ids, True)
    if len(valid)!=len(ids):
        raise HTTPException(409, 'A selected batch has closed. Review your batches before saving.')
    return [valid[i] for i in ids]



def _et24_test_scope(db, tp, entry_id, action, lock=False):
    """Return active copies of an unlinked timetable test for explicit review.
    tp=None is reserved for authenticated admin handlers. No Exam is changed.
    """
    from models import TimetableEntry as T
    from lecture_audience import timetable_test_title
    if action not in ('edit', 'reschedule'):
        raise HTTPException(400, 'Choose edit or reschedule for a test.')
    def allowed(e):
        return bool(e and e.archive_gen_id is None and e.status in (None, '', 'approved')
                    and (tp is None or _can_delete_schedule(tp, e)))
    source = db.query(T).options(defer(T.shift_plan)).filter(T.id == entry_id).first()
    if not allowed(source) or not _tt_is_test_entry(source):
        raise HTTPException(409, 'This test slot is unavailable. Refresh the timetable.')

    # A correction may have been made to just one copy. Lock the day in stable
    # order and compare the original test identity, independent of its time.
    q = db.query(T).options(defer(T.shift_plan)).filter(T.archive_gen_id.is_(None))
    if source.batch_id and source.entry_date:
        q = q.filter(T.teacher_id == source.teacher_id, T.entry_date == source.entry_date,
                     T.batch_id.isnot(None))
    else:
        q = q.filter(T.id == entry_id)
    q = q.order_by(T.id)
    entries = (q.populate_existing().with_for_update() if lock else q).all()
    origin = next((e for e in entries if e.id == entry_id), None)
    batches = _et14_batch_rows(db, {e.batch_id for e in entries if e.batch_id}, lock)
    def eligible(e):
        if (not allowed(e) or e.completed or e.linked_test_id or e.mirror_of_id
                or not _tt_is_test_entry(e)):
            return False
        if e.batch_id is None:
            return True
        b = batches.get(e.batch_id)
        return bool(b and (not e.entry_date or (
            (not b.start_date or e.entry_date >= b.start_date)
            and (not b.end_date or e.entry_date <= b.end_date))))

    if not eligible(origin):
        raise HTTPException(409, 'This test is linked, completed or outside the active timetable. Refresh and review it.')
    def norm(value):
        return ' '.join(str(value or '').casefold().split())
    def grade(value):
        text = norm(value)
        m = re.fullmatch(r'(?:class\s*)?(\d{1,2})', text)
        return m.group(1) if m else text
    def key(e):
        b = batches.get(e.batch_id)
        title = norm(e.chapter)
        if not b or not e.entry_date or not title or not norm(e.subject):
            return None
        # Imported events include non-exam activities. Never promote them to
        # a multi-batch test based on a date or time alone.
        if not (norm(e.entry_type) in ('test', 'exam') or timetable_test_title(title)
                or re.search(r'\b(?:exams?|examination|quiz)\b', title)):
            return None
        cls = grade(e.class_name) or grade(b.class_level)
        if not cls or (b.class_level and grade(b.class_level) != cls):
            return None
        mode = norm(b.report_mode) or ('crash' if 'crash' in norm(b.name) else 'regular')
        return (e.teacher_id, e.entry_date, norm(e.subject), cls, title, norm(e.part), mode)
    origin_key = key(origin)
    same = {}
    if origin_key is not None:
        for e in entries:
            if eligible(e) and key(e) == origin_key:
                same.setdefault(e.batch_id, []).append(e)
    # One copy per current batch run. A repeated source title on this day
    # would make every sister ambiguous, so keep only the selected source.
    chosen = [origin]
    skipped = 0
    if len(same.get(origin.batch_id, ())) > 1:
        skipped = len(same)
    else:
        for bid, members in same.items():
            if bid == origin.batch_id:
                continue
            if len(members) != 1:
                skipped += 1
            else:
                chosen.append(members[0])
    items, meta = [], []
    for row in chosen:
        b = batches.get(row.batch_id)
        label = clock_display(row.time_text)
        items.append(dict(id=row.id, batch_id=row.batch_id,
                          batch=(b.name or 'Batch') if b else 'Global timetable',
                          session=b.session if b else '', class_name=row.class_name or '',
                          is_this=row.id == entry_id, time_text=label,
                          entry_date=str(row.entry_date or ''),
                          different_time=label != clock_display(origin.time_text)))
        meta.append(list(b) if b else None)
    actor = ['teacher', tp.id] if tp is not None else ['admin']
    snapshot = _et14_snapshot(action, chosen, [actor, entry_id, meta])
    return dict(batches=items, snapshot=snapshot, skipped=skipped, is_test=True), chosen


def _et14_scope(db, tp, entry_id, action, lock=False):
    from models import TimetableEntry as T
    if action not in ('edit','reschedule','notes','report','lecture','material'):
        raise HTTPException(400, 'Choose a valid timetable action.')
    # Find the source without a lock, then read its whole slot in ID order.
    # Two editors opening different members acquire locks in the same order.
    source = db.query(T).options(defer(T.shift_plan)).filter(T.id==entry_id).first()
    if not _can_delete_schedule(tp,source):
        raise HTTPException(404, 'This class is unavailable. Refresh the timetable.')
    if action in ('edit', 'reschedule') and _tt_is_test_entry(source):
        return _et24_test_scope(db, tp, entry_id, action, lock)
    single = not (source.batch_id and source.entry_date and source.subject and (source.time_text or '').strip())
    q = db.query(T).options(defer(T.shift_plan)).filter(T.archive_gen_id.is_(None))
    if single:
        q = q.filter(T.id==entry_id)
    else:
        q = q.filter(T.teacher_id==source.teacher_id,T.subject==source.subject,
                     T.entry_date==source.entry_date,T.batch_id.isnot(None))
    q = q.order_by(T.id)
    entries = (q.populate_existing().with_for_update() if lock else q).all()
    origin = next((e for e in entries if e.id==entry_id),None)
    if not _can_delete_schedule(tp,origin):
        raise HTTPException(409,'This class has changed. Refresh the timetable.')
    batches = _et14_batch_rows(db,{e.batch_id for e in entries if e.batch_id},lock)
    def valid(e):
        if e.status not in (None,'','approved') or not _can_delete_schedule(tp,e):
            return False
        if e.batch_id is None:
            return True
        b = batches.get(e.batch_id)
        return bool(b and (not e.entry_date or ((not b.start_date or e.entry_date>=b.start_date)
                       and (not b.end_date or e.entry_date<=b.end_date))))
    def is_lesson(e):
        return e.entry_type in ('chapter','lecture') and not e.linked_test_id and not _tt_is_test_entry(e)
    if not valid(origin):
        raise HTTPException(409,'This class is no longer available in the active timetable.')
    if action in ('report','lecture','notes','material') and not is_lesson(origin):
        raise HTTPException(409,'Select a lesson for class notes. Tests and events do not accept class reports.')
    if action=='notes' and not origin.completed:
        raise HTTPException(409,'Submit the class report first.')
    if action=='reschedule' and origin.completed:
        raise HTTPException(409,'Completed classes cannot be rescheduled.')
    def norm(s):
        return (s or '').strip().casefold()
    def matches(e):
        if single or e.batch_id==origin.batch_id or not valid(e):
            return False
        if not (is_lesson(e) and is_lesson(origin)) or clock_display(e.time_text) != clock_display(origin.time_text):
            return False
        if (norm(e.chapter),norm(e.part))!=(norm(origin.chapter),norm(origin.part)):
            return False
        mode = lambda row: norm(batches[row.batch_id].report_mode) or 'regular'
        if mode(e)!=mode(origin):
            return False
        day = bool(re.fullmatch(r'day\s*\d+',norm(origin.part)))
        if not norm(origin.chapter) and not day:
            return False
        if (day or mode(origin)=='crash') and e.class_name!=origin.class_name:
            return False
        if action in ('edit','reschedule') and bool(e.completed)!=bool(origin.completed):
            return False
        if action=='report' and not origin.completed and (e.completed or e.mirror_of_id):
            return False
        if action=='notes' or (action=='report' and origin.completed):
            return bool(e.completed and (e.mirror_of_id or e.id)==(origin.mirror_of_id or origin.id))
        return True

    by_batch = {}
    for row in entries:
        if matches(row):
            by_batch.setdefault(row.batch_id,[]).append(row)
    # Never guess between two identical slots in one course.
    chosen = [origin] + [v[0] for v in by_batch.values() if len(v)==1]
    if action=='notes':
        states = _today_material_states(db,chosen,[origin.subject])
        if 'notes' in states[origin.id]:
            raise HTTPException(409,'Notes already exist for this class. Refresh your timetable.')
        chosen = [e for e in chosen if 'notes' not in states[e.id]]
    items = []
    meta = []
    for e in chosen:
        b = batches.get(e.batch_id)
        items.append(dict(id=e.id,batch_id=e.batch_id,batch=(b.name or 'Batch') if b else 'Global timetable',
                          session=b.session if b else '',class_name=e.class_name or '',is_this=e.id==entry_id))
        meta.append(list(b) if b else None)
    preview = dict(batches=items, snapshot=_et14_snapshot(action,chosen,[tp.id,entry_id,meta]),
                   skipped=sum(len(v)>1 for v in by_batch.values()))
    # Distinguish a changed source lesson from a changed list of recipients.
    # The form can refresh recipients in place, but must not silently retarget a PDF.
    if action in ('report', 'notes'):
        preview['lesson_revision'] = _et14_snapshot(action, [origin], [tp.id, meta[0]])
    return preview,chosen


@router.get('/timetable-entry/{entry_id}/targets')
def _et14_preview(entry_id:int, action:str, db:Session=Depends(get_db), current_user=Depends(get_teacher)):
    tp = get_teacher_profile(current_user,db)
    return _et14_scope(db,tp,entry_id,action)[0]


def _et14_select(db,tp,entry_id,action,payload):
    sel = payload.get('batch_selection')
    ids = sel.get('entry_ids') if isinstance(sel,dict) else None
    if (not isinstance(ids,list) or not ids or len(ids)>500 or
            any(type(n) is not int or n<=0 for n in ids) or entry_id not in ids or len(set(ids))!=len(ids)):
        raise HTTPException(400,'Keep the current batch selected and review your selection.')
    scope = _et14_scope if tp is not None else _et24_test_scope
    data,entries = scope(db,tp,entry_id,action,lock=True)
    wanted = set(ids)
    if sel.get('snapshot') != data['snapshot'] or not wanted.issubset(e.id for e in entries):
        raise HTTPException(409,'The timetable or batch list changed. Reopen the form and review the batches.')
    return [e for e in entries if e.id in wanted]




@router.post('/material-batches')
def _et14_material(background_tasks: BackgroundTasks, file: UploadFile = File(...),
                   details: str = Form(...), db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    """Upload one PDF and commit one material per reviewed destination together."""
    import r2_storage
    try:
        p = json.loads(details)
        if not isinstance(p,dict):
            raise ValueError
        subject = str(p.get("subject") or "").strip()
        grade = str(p.get("class_name") or "").strip()
        chapter = str(p.get("chapter") or "").strip()
        kind = p.get("material_type")
        duration = int(p.get("duration_min") or 0) if kind=='test' else 0
        if not subject or len(subject)>60 or len(grade)>40 or kind not in ('notes','other','test','dpp'):
            raise ValueError
        if kind=='test' and not 0 < duration <= 10080:
            raise ValueError
    except (ValueError,TypeError,OverflowError):
        raise HTTPException(400,"Check the subject, class and material type.")
    tp = get_teacher_profile(current_user,db)
    raw = file.file.read(20*1024*1024+1)
    if len(raw)>20*1024*1024 or b'%PDF-' not in raw[:1024]:
        raise HTTPException(400,"Choose a valid PDF up to 20 MB.")
    filename = (file.filename or 'Material.pdf')[:200]
    title = (str(p.get('title') or '').strip() or filename)[:200]
    category = str(p.get('category') or '').strip()[:60] or None
    if kind=='other' and not category:
        raise HTTPException(400,'Enter a category.')
    try:
        if 'batch_selection' in p:
            eid = p.get('entry_id')
            if type(eid) is not int or 'audience_batches' in p or kind!='notes':
                raise HTTPException(400,'Choose the timetable class again.')
            rows = _et14_select(db,tp,eid,'material',p)
            source = rows[0]
            if (not source.batch_id or not _subj_eq(source.subject,subject)
                    or chapter!=(source.chapter or '').strip()):
                raise HTTPException(409,'The timetable no longer matches this upload.')
            subject = source.subject
            targets = [(e.batch_id,e.class_name,e.chapter,e.part) for e in rows]
        else:
            batches = _et14_manual(db,tp,p)
            if _SR is not None:
                subject = _SR.canon_display(subject,grade)
            fixed = _subj_class_digits(db,subject)
            explicit = fixed or _cls_digits_t(grade)
            targets = []
            for b in batches:
                level = _cls_digits_t(b.class_level or '')
                if level and explicit and level!=explicit:
                    raise HTTPException(400,'The selected class does not match the batch. Review the list.')
                targets.append((b.id,'Class '+(explicit or level or '12'),chapter,None))
        stored = r2_storage.store_file_value(r2_storage.new_key("materials",filename), raw, "application/pdf")
        if not stored:
            raise HTTPException(503,"Could not store the PDF. Please retry.")
        for bid,level,ch,part in targets:
            db.add(Material(teacher_id=tp.id,teacher_name=current_user.name,subject=subject,
                class_name=level,chapter=ch,part=part,material_type=kind,title=title,
                category=category,filename=filename,content_b64=stored,duration_min=duration or None,batch_id=bid))
        db.commit()
    except Exception:
        db.rollback()
        raise
    label = {'notes':'Class Notes','dpp':'DPP','test':'Test'}.get(kind,category or 'Material')
    background_tasks.add_task(_et14_material_alerts,[(bid,g) for bid,g,_,_ in targets],subject,label,title)
    return {"uploaded":len(targets)}


def _et14_material_alerts(targets,subject,label,title):
    from database import SessionLocal
    db = SessionLocal()
    try:
        audience = set()
        for bid,level in targets:
            audience.update(_tt_student_users(db,subject,bid,level))
        for uid in audience:
            notify(db,uid,("New "+label+" · "+subject)[:180],title[:200],"new_material")
        db.commit()
    except Exception:
        db.rollback()
    finally:
        db.close()

