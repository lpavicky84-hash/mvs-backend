"""
Academic Calendar — session-wise NIOS exam schedule.

- Admin defines tentative dates per exam session ("April 2027", "October 2027" ...).
- Only admin writes create calendars. April and October start with a template.
- On Demand is one separate, yearless calendar with explicitly published dates.
- Students see ONLY their own session (resolved from StudentProfile.exam_session),
  with a live progress timeline, avatar, countdown and tentative-date reminders.
- Teachers see all sessions, read-only.

All dates are plain ISO date strings ("YYYY-MM-DD") inside the JSON `data` column, so there
is zero timezone ambiguity. "Today" for progress/reminders uses IST (ist_today()).
"""
from fastapi import APIRouter, Depends, HTTPException, Body, BackgroundTasks, Response
from sqlalchemy.orm import Session
from datetime import date, datetime, timedelta
import re
import json
from types import SimpleNamespace
from urllib.parse import urlsplit
from sqlalchemy.exc import IntegrityError

from database import get_db
from security import get_student, get_teacher, get_admin
from models import (
    AcademicCalendar, AcademicCalReminderLog, StudentProfile, AppSetting,
    Notification, ist_today,
)

router = APIRouter(prefix="/api", tags=["Academic Calendar"])

# ---------------------------------------------------------------------------
# Milestone definitions (fixed order + labels). Dates come from the template.
# kind: normal | window (start..end) | exam (has hall_ticket) | last_date | result
# ---------------------------------------------------------------------------
MILESTONES = [
    {"key": "tma_questions",       "title": "TMA Questions",              "subtitle": "Tutor Marked Assignment questions released",            "kind": "normal"},
    {"key": "tma_submission",      "title": "TMA Submission",             "subtitle": "Online submission commences",                           "kind": "normal"},
    {"key": "tma_last_date",       "title": "Last Date for TMA Submission","subtitle": "Final deadline to submit your assignments",             "kind": "last_date"},
    {"key": "exam_fee",            "title": "Exam Fee",                   "subtitle": "Examination fee payment window",                        "kind": "window"},
    {"key": "pcp_classes",         "title": "PCP Classes",                "subtitle": "Attend 5 PCP classes for practical subjects (10 PCP marks)","kind": "normal"},
    {"key": "practical_exam",      "title": "Practical Examination",      "subtitle": "Practical examinations commence",                       "kind": "exam"},
    {"key": "theory_exam",         "title": "Theory Examination",         "subtitle": "Theory examinations commence",                          "kind": "exam"},
    {"key": "final_result",        "title": "Final Result",               "subtitle": "Result to be declared around",                          "kind": "result"},
    {"key": "marksheet_digilocker","title": "Marksheet on DigiLocker",    "subtitle": "Digital marksheet available on DigiLocker",             "kind": "result"},
    {"key": "original_marksheet",  "title": "Original Marksheet",         "subtitle": "Original marksheet dispatched by post",                 "kind": "result"},
]
_MILE_META = {m["key"]: m for m in MILESTONES}

DEFAULT_YOUTUBE = "https://www.youtube.com/@ManishVermaOfficial"
DEFAULT_NOTE = ("All dates shown are tentative. Confirmed dates are announced on our official "
                "Manish Verma Official channel — stay connected and keep preparing.")

_MON3 = {1: "Jan", 2: "Feb", 3: "Mar", 4: "Apr", 5: "May", 6: "Jun",
         7: "Jul", 8: "Aug", 9: "Sep", 10: "Oct", 11: "Nov", 12: "Dec"}
_MON_FULL = {"jan": "January", "feb": "February", "mar": "March", "apr": "April",
             "may": "May", "jun": "June", "jul": "July", "aug": "August",
             "sep": "September", "oct": "October", "nov": "November", "dec": "December"}


def _iso(y, m, d):
    return date(y, m, d).isoformat()


# ---------------------------------------------------------------------------
# Session parsing -> canonical "April 2027" / "October 2027"
# ---------------------------------------------------------------------------
ON_DEMAND = "On Demand"
# This is a profile session, independent of course name, selected batch and public exam year.
_OD_STAGES = [{"key": "registration", "title": "Registration", "subtitle": "Registration window", "kind": "window"}] + [
    _MILE_META[key] for key in ("exam_fee", "practical_exam", "theory_exam", "final_result",
                                "marksheet_digilocker", "original_marksheet")
]
_OD_BY_KEY = {m["key"]: m for m in _OD_STAGES}


def canon_session(s):
    """Match an explicit session ID or label. Never infer a month from a stream or batch."""
    t = re.sub(r"[\s\-_/.,'’–—]+", " ", str(s or "").casefold()).strip()
    if re.search(r"\b(?:on *demand|odes?)(?=\b|20\d\d\b)", t):
        return ON_DEMAND
    if not t or re.search(r"\bstream *2\b", t):
        return ""
    # Require one unambiguous month and a four-digit year. Reject ranges and multiple sessions.
    month = r"(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
    if len(re.findall(r"(?<![a-z])" + month + r"(?![a-z])", t)) != 1:
        return ""
    matches = re.findall(r"\b" + month + r" *(20\d{2})\b", t)
    matches += [(m, y) for y, m in re.findall(r"\b(20\d{2}) *" + month + r"\b", t)]
    if len(matches) != 1 or len(re.findall(r"20\d{2}", t)) != 1:
        return ""
    m, year = matches[0]
    return _MON_FULL[m[:3]] + " " + year


def _profile_resolver(db):
    """Resolve custom syllabus session IDs once per request, only when needed."""
    aliases = None
    memo = {}

    def resolve(raw):
        nonlocal aliases
        key = str(raw or "").strip().casefold()
        if key in memo:
            return memo[key]
        value = canon_session(key)
        if not value and key and not re.fullmatch(r"stream[\s_-]*[12]( examination)?", key):
            if aliases is None:
                row = db.query(AppSetting.value).filter(AppSetting.key == "syl_sessions").first()
                try:
                    items = json.loads(row[0]) if row and row[0] else []
                except (TypeError, ValueError):
                    items = []
                aliases = {str(x["id"]).strip().casefold(): canon_session(x.get("label"))
                           for x in (items if isinstance(items, list) else [])
                           if isinstance(x, dict) and x.get("id")}
            value = aliases.get(key, "")
        memo[key] = value
        return value
    return resolve


def _canonical_profile(db, uid):
    # Match Student Profile on older installations with duplicate profile rows.
    from student_routes import get_student_profile
    return get_student_profile(SimpleNamespace(id=uid), db)


def _audiences(db):
    resolve = _profile_resolver(db)
    profiles, duplicates = {}, set()
    for uid, raw in db.query(StudentProfile.user_id, StudentProfile.exam_session):
        if not uid:
            continue
        if uid in profiles:
            duplicates.add(uid)
        profiles[uid] = raw
    for uid in duplicates:
        profiles[uid] = _canonical_profile(db, uid).exam_session
    result = {}
    for uid, raw in profiles.items():
        key = resolve(raw)
        if key:
            result.setdefault(key, []).append(uid)
    return result


def session_parts(session):
    """'April 2027' -> ('April', 2027). Unknown -> ('', 0)."""
    c = canon_session(session)
    if not c:
        return "", 0
    if c == ON_DEMAND:
        return ON_DEMAND, 0
    word, yr = c.split(" ")
    return word, int(yr)


# ---------------------------------------------------------------------------
# Template: default tentative dates for a session type + exam year.
# April session = NIOS April <year> examination. October session = October <year>.
# ---------------------------------------------------------------------------
def default_milestones(session_type, year):
    st = (session_type or "").strip().lower()
    if st not in ("april", "october"):
        return []
    year = int(year)
    out = []

    def add(key, date_iso=None, end_date=None, hall_ticket=None, date_label=None, subtitle=None):
        meta = _MILE_META[key]
        out.append({
            "key": key,
            "title": meta["title"],
            "subtitle": subtitle if subtitle is not None else meta["subtitle"],
            "kind": meta["kind"],
            "date": date_iso,
            "end_date": end_date,
            "hall_ticket": hall_ticket,
            "date_label": date_label,
            "video_url": None,
        })

    if st == "april":
        y = year
        add("tma_questions",        _iso(y - 1, 9, 15), subtitle="Session %d–%02d questions released" % (y - 1, y % 100))
        add("tma_submission",       _iso(y - 1, 11, 15))
        add("tma_last_date",        _iso(y, 1, 31))
        add("exam_fee",             _iso(y - 1, 11, 21), end_date=_iso(y - 1, 12, 20))
        add("pcp_classes",          _iso(y, 2, 1))
        add("practical_exam",       _iso(y, 3, 15), hall_ticket=_iso(y, 3, 10))
        add("theory_exam",          _iso(y, 4, 10), hall_ticket=_iso(y, 3, 30))
        add("final_result",         _iso(y, 6, 7))
        add("marksheet_digilocker", _iso(y, 6, 15))
        add("original_marksheet",   _iso(y, 7, 31), date_label="End of July %d" % y)
    else:  # october (default)
        y = year
        add("tma_questions",        None, date_label="Available now",
            subtitle="Session %d–%02d questions released" % (y - 1, y % 100))
        add("tma_submission",       _iso(y, 5, 15))
        add("tma_last_date",        _iso(y, 7, 31))
        add("exam_fee",             _iso(y, 5, 21), end_date=_iso(y, 6, 20))
        add("pcp_classes",          _iso(y, 8, 1))
        add("practical_exam",       _iso(y, 9, 14), hall_ticket=_iso(y, 9, 8))
        add("theory_exam",          _iso(y, 10, 14), hall_ticket=_iso(y, 10, 5))
        add("final_result",         _iso(y + 1, 1, 20))
        add("marksheet_digilocker", _iso(y + 1, 1, 30))
        add("original_marksheet",   _iso(y + 1, 3, 5))
    return out


def _calendar(db, session_label):
    """Read-only lookup. Missing or deleted calendars stay unpublished."""
    canon = canon_session(session_label)
    if not canon:
        return None
    return db.query(AcademicCalendar).filter(AcademicCalendar.session == canon).first()


# ---------------------------------------------------------------------------
# Display helpers + progress state
# ---------------------------------------------------------------------------
def _pd(iso):
    try:
        return datetime.strptime(iso, "%Y-%m-%d").date()
    except Exception:
        return None


def _fmt(iso):
    d = _pd(iso)
    if not d:
        return ""
    return "%d %s %d" % (d.day, _MON3[d.month], d.year)


def _fmt_long(iso):
    d = _pd(iso)
    if not d:
        return ""
    return "%d %s %d" % (d.day, _MON_FULL[_MON3[d.month].lower()], d.year)


def compute_state(cal, today=None):
    """Attach status + display dates to each milestone and compute hero/next/progress."""
    today = today or ist_today()
    mi = []
    for m in (cal.data or []):
        d = _pd(m.get("date"))
        end = _pd(m.get("end_date")) or d
        mi.append({**m, "_d": d, "_end": end})

    dated = [m for m in mi if m["_d"]]
    done, future = [], []
    for m in dated:
        if m["_end"] and m["_end"] < today:
            done.append(m)
        else:
            future.append(m)
    future.sort(key=lambda m: m["_d"])
    current = future[0] if future else None
    nxt = future[1] if len(future) > 1 else None

    def status_for(m):
        if current and m["key"] == current["key"]:
            return "current"
        if m["_end"] and m["_end"] < today:
            return "done"
        if nxt and m["key"] == nxt["key"]:
            return "next"
        if not m["_d"]:
            return "done"  # dateless (e.g. released) -> treated as completed
        return "upcoming"

    out_mi = []
    for m in mi:
        st = status_for(m)
        date_disp = m.get("date_label") or _fmt(m.get("date"))
        sub = m.get("subtitle") or ""
        extra = ""
        if m.get("kind") == "window" and m.get("end_date"):
            extra = "%s – %s" % (_fmt(m.get("date")), _fmt(m.get("end_date")))
        if m.get("kind") == "exam" and m.get("hall_ticket"):
            sub = "Hall ticket to be issued by %s" % _fmt_long(m.get("hall_ticket"))
        out_mi.append({
            "key": m["key"], "title": m["title"], "subtitle": sub, "kind": m.get("kind"),
            "date": m.get("date"), "end_date": m.get("end_date"), "hall_ticket": m.get("hall_ticket"),
            "date_display": date_disp, "range_display": extra, "status": st,
            "video_url": m.get("video_url") or None,
            "last_date": None,
        })

    # TMA submission: surface the last-date milestone inline as a red tag too
    last_tma = next((m for m in out_mi if m["key"] == "tma_last_date"), None)
    if last_tma and last_tma.get("date"):
        sub_m = next((m for m in out_mi if m["key"] == "tma_submission"), None)
        if sub_m:
            sub_m["last_date"] = _fmt_long(last_tma["date"])

    # Order the timeline chronologically — whichever date comes first shows first.
    # Dateless milestones (e.g. "Available now") lead the list.
    out_mi.sort(key=lambda m: (0, "") if not m.get("date") else (1, m["date"]))

    total = len(mi)
    done_ct = len([m for m in out_mi if m["status"] == "done"])

    hero = None
    if done:
        done.sort(key=lambda m: m["_d"])
        hero = {"title": done[-1]["title"], "key": done[-1]["key"]}
    elif current:
        hero = {"title": current["title"], "key": current["key"]}

    next_info = None
    if current:
        days = (current["_d"] - today).days
        window_active = current.get("_end") and current["_d"] <= today <= current["_end"]
        if window_active:
            label, when = "Ongoing now", "Open until %s" % _fmt_long(current.get("end_date"))
            days = 0
        elif days <= 0:
            label, when = "Starts today", "%s" % _fmt_long(current.get("date"))
            days = 0
        else:
            label, when = ("Next: %s begins" % current["title"]), "Starts %s" % _fmt_long(current.get("date"))
        next_info = {"key": current["key"], "title": current["title"],
                     "days_left": days, "label": label, "when": when,
                     "date_display": current.get("date_label") or _fmt(current.get("date"))}

    return {
        "milestones": out_mi,
        "hero": hero,
        "next": next_info,
        "progress": {"done": done_ct, "total": total,
                     "pct": int(round(100.0 * done_ct / total)) if total else 0},
        "today": today.isoformat(),
    }


def _cal_public(cal, with_state=True):
    out = {
        "session": cal.session, "session_type": cal.session_type, "year": cal.year,
        "youtube_url": cal.youtube_url or DEFAULT_YOUTUBE,
        "note": cal.note or DEFAULT_NOTE,
        "milestones": cal.data or [],
    }
    if with_state:
        out.update(compute_state(cal))
    return out


# ---------------------------------------------------------------------------
# Reminders — 2 days / 1 day before + on the start day of each dated milestone.
# Idempotent via AcademicCalReminderLog. Runs at startup and (throttled) on hits.
# ---------------------------------------------------------------------------
# Timestamp throttle (seconds). A per-day flag was wrong: if the calendar was created
# AFTER the startup run (lazy creation on first view), the day's reminder never fired.
# A short time throttle + the DB reminder-log (idempotent per rkey) means the reminder is
# picked up within a few minutes of becoming due, and is still never sent twice.
_last_run = {"at": 0.0}
_RUN_EVERY_SEC = 600  # re-scan at most every 10 minutes


def _students_for_session(db, canon):
    return _audiences(db).get(canon_session(canon), [])


def run_calendar_reminders(db, force=False):
    import time as _time
    now_ts = _time.time()
    if not force and _last_run["at"] and (now_ts - _last_run["at"]) < _RUN_EVERY_SEC:
        return 0
    _last_run["at"] = now_ts
    today = ist_today()
    sent = 0
    try:
        cals = db.query(AcademicCalendar).all()
    except Exception:
        return 0
    session_uids = None
    for cal in cals:
        for m in (cal.data or []):
            d = _pd(m.get("date"))
            if not d:
                continue
            for offset in (2, 1, 0):
                if (d - timedelta(days=offset)) != today:
                    continue
                rkey = "%s|%s|%d|%s" % (cal.session, m.get("key"), offset, today.isoformat())
                try:
                    exists = db.query(AcademicCalReminderLog).filter(
                        AcademicCalReminderLog.rkey == rkey).first()
                except Exception:
                    exists = None
                if exists:
                    continue
                if session_uids is None:
                    session_uids = _audiences(db)
                uids = session_uids.get(cal.session, [])
                title, msg = _reminder_text(m, offset, d)
                # bulk insert — a session can have thousands of students; one commit each.
                notifs = [Notification(user_id=uid, title=title, message=msg,
                                       notif_type="academic_calendar", link="acalendar")
                          for uid in uids]
                if notifs:
                    db.bulk_save_objects(notifs)
                    sent += len(notifs)
                db.add(AcademicCalReminderLog(rkey=rkey))
                db.commit()
    return sent


def _reminder_text(m, offset, d):
    title_m = m.get("title") or "Academic milestone"
    when = _fmt_long(m.get("date"))
    if offset == 2:
        title = "%s begins in 2 days" % title_m
        lead = "is tentatively scheduled to begin in 2 days"
    elif offset == 1:
        title = "%s begins tomorrow" % title_m
        lead = "is tentatively scheduled to begin tomorrow"
    else:
        title = "%s begins today" % title_m
        lead = "tentatively begins today"
    msg = ("Reminder: %s %s (%s). Please note this is a tentative date — confirmed dates are "
           "announced on our official Manish Verma Official channel. Stay connected and keep "
           "preparing." % (title_m, lead, when))
    return title, msg


def _maybe_run_reminders(db):
    try:
        run_calendar_reminders(db)
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass


# ===========================================================================
# STUDENT
# ===========================================================================
def _background_calendar_reminders():
    from database import SessionLocal
    with SessionLocal() as db:
        _maybe_run_reminders(db)


@router.get("/student/academic-calendar")
def student_calendar(db: Session = Depends(get_db), current_user=Depends(get_student),
                     background_tasks: BackgroundTasks = None, response: Response = None):
    if response is not None:
        response.headers["Cache-Control"] = "private, no-store"
    sp = StudentProfile
    rows = db.query(
        sp.id, sp.exam_session,
        ((sp.photo_b64.isnot(None)) & (sp.photo_b64 != "")).label("has_photo"),
    ).filter(sp.user_id == current_user.id).all()
    if not rows:
        raise HTTPException(404, "Student profile not found")
    row = rows[0]
    if len(rows) > 1:
        selected_id = _canonical_profile(db, current_user.id).id
        row = next(r for r in rows if r.id == selected_id)
    canon = _profile_resolver(db)(row.exam_session)
    if not canon:
        return {"has_session": False, "status": "session_required", "session": "",
                "message": "Please check your exam session in Profile or contact the MVS team."}
    cal = _calendar(db, canon)
    if (not cal or cal.session != canon or not cal.data or
            (canon == ON_DEMAND and not any(_pd(m.get("date")) for m in cal.data))):
        # Older clients use has_session as the switch for rendering the full timeline.
        return {"has_session": False, "status": "coming_soon", "session": canon,
                "message": "Coming soon. Your %s calendar has not been published yet." % canon}
    if background_tasks is not None:
        import time
        if not _last_run["at"] or time.time() - _last_run["at"] >= _RUN_EVERY_SEC:
            background_tasks.add_task(_background_calendar_reminders)
    out = _cal_public(cal)
    out.update(has_session=True, status="published", has_photo=bool(row.has_photo),
               student_name=getattr(current_user, "name", "") or "")
    return out


# ===========================================================================
# TEACHER (read-only, all sessions)
# ===========================================================================
@router.get("/teacher/academic-calendars")
def teacher_calendars(db: Session = Depends(get_db), current_user=Depends(get_teacher),
                      preview: bool = False, selected: str = ""):
    # The selector does not need each calendar's timeline or notes.
    a = AcademicCalendar
    cals = _sorted_cals(db.query(a.session, a.session_type, a.year).order_by(a.year.desc()).all())
    result = {"sessions": [{"session": c.session, "session_type": c.session_type, "year": c.year}
                           for c in cals]}
    if preview and cals:
        label = selected if any(c.session == selected for c in cals) else cals[0].session
        current = db.query(a).filter(a.session == label).first()
        if current:
            result["preview"] = _cal_public(current)
    return result


@router.get("/teacher/academic-calendar/{session}")
def teacher_calendar_one(session: str, db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    cal = _calendar(db, session)
    if not cal:
        raise HTTPException(404, "Calendar not found")
    return _cal_public(cal)


# ===========================================================================
# ADMIN (full control)
# ===========================================================================
def _sorted_cals(cals):
    order = {"January": 1, "February": 2, "March": 3, "April": 4, "May": 5, "June": 6,
             "July": 7, "August": 8, "September": 9, "October": 10, "November": 11, "December": 12}
    return sorted(cals, key=lambda c: (-(c.year or 0), -order.get(c.session_type, 0)))


@router.get("/admin/academic-calendars")
def admin_calendars(db: Session = Depends(get_db), _=Depends(get_admin)):
    cals = _sorted_cals(db.query(AcademicCalendar).all())
    counts = {label: len(ids) for label, ids in _audiences(db).items()}
    _maybe_run_reminders(db)
    return {"sessions": [{"session": c.session, "session_type": c.session_type, "year": c.year,
                          "youtube_url": c.youtube_url or DEFAULT_YOUTUBE,
                          "milestones": len(c.data or []),
                          "students": counts.get(c.session, 0)} for c in cals],
            "on_demand": {"session": ON_DEMAND, "students": counts.get(ON_DEMAND, 0),
                          "stages": _OD_STAGES, "youtube_url": DEFAULT_YOUTUBE},
            "known_student_sessions": sorted([k for k in counts.keys()]),
            "next_suggestion": _next_suggestion(db)}


@router.get("/admin/academic-calendar/{session}")
def admin_calendar_one(session: str, db: Session = Depends(get_db), _=Depends(get_admin)):
    cal = _calendar(db, session)
    if not cal:
        raise HTTPException(404, "Calendar not found")
    return _cal_public(cal)


def _checked_url(raw):
    value = str(raw or "").strip()
    if value:
        try:
            u = urlsplit(value)
            if u.scheme not in ("https", "http") or not u.hostname or len(value) > 500:
                raise ValueError
        except ValueError:
            raise HTTPException(400, "Enter a valid http or https link.")
    return value


def _on_demand_rows(incoming):
    # Only dated milestones explicitly submitted for this calendar can be published.
    if not isinstance(incoming, list):
        raise HTTPException(400, "Enter at least one On Demand date.")
    rows, seen = [], set()
    for item in incoming:
        key = item.get("key") if isinstance(item, dict) else None
        if not isinstance(key, str) or key not in _OD_BY_KEY or key in seen:
            raise HTTPException(400, "Use only the On Demand stages, once each.")
        seen.add(key)
        meta = _OD_BY_KEY[key]
        if not any(item.get(k) for k in ("date", "end_date", "hall_ticket", "video_url")):
            continue
        days = {}
        for field in ("date", "end_date", "hall_ticket"):
            raw = item.get(field)
            day = _pd(raw)
            if (raw and (not day or raw != day.isoformat())) or (field == "date" and not day):
                raise HTTPException(400, "Check the date for %s." % meta["title"])
            days[field] = raw or None
        end, hall = days["end_date"], days["hall_ticket"]
        if end and (meta["kind"] != "window" or end < days["date"]):
            raise HTTPException(400, "Check the end date for %s." % meta["title"])
        if hall and (meta["kind"] != "exam" or hall > days["date"]):
            raise HTTPException(400, "Hall ticket dates must be on or before the exam.")
        rows.append({**meta, **days, "date_label": None, "video_url": _checked_url(item.get("video_url")) or None})
    if not rows:
        raise HTTPException(400, "Enter at least one On Demand date.")
    return rows


@router.post("/admin/academic-calendar")
def admin_create_calendar(payload: dict = Body(...), db: Session = Depends(get_db), _=Depends(get_admin)):
    st = str(payload.get("session_type") or "").strip().title()
    yr = payload.get("year")
    label = payload.get("session")
    if not st and label:
        st, yr = session_parts(label)
    if canon_session(st) == ON_DEMAND:
        st, yr, canon = ON_DEMAND, 0, ON_DEMAND
    else:
        if st not in ("April", "October"):
            raise HTTPException(400, "Select April, October or On Demand.")
        if not yr and label:
            _, yr = session_parts(label)
        if not re.fullmatch(r"20\d{2}", str(yr)):
            raise HTTPException(400, "A valid exam year is required")
        yr = int(yr)
        canon = "%s %d" % (st, yr)
    if label and canon_session(label) != canon:
        raise HTTPException(400, "Session does not match the selected calendar.")
    if _calendar(db, canon):
        raise HTTPException(409, "Calendar for %s already exists" % canon)
    if st == ON_DEMAND:
        data = _on_demand_rows(payload.get("milestones"))
        youtube_url = _checked_url(payload.get("youtube_url")) or DEFAULT_YOUTUBE
        note = str(payload.get("note") or "").strip()
    else:
        data, youtube_url, note = default_milestones(st, yr), DEFAULT_YOUTUBE, ""
    cal = AcademicCalendar(session=canon, session_type=st, year=yr, data=data,
                           youtube_url=youtube_url, note=note)
    db.add(cal)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        if _calendar(db, canon):
            raise HTTPException(409, "Calendar for %s already exists" % canon)
        raise
    db.refresh(cal)
    return _cal_public(cal)


@router.put("/admin/academic-calendar/{session}")
def admin_update_calendar(session: str, payload: dict = Body(...),
                          db: Session = Depends(get_db), _=Depends(get_admin)):
    cal = _calendar(db, session)
    if not cal:
        raise HTTPException(404, "Calendar not found")
    if cal.session == ON_DEMAND:
        if "milestones" in payload:
            cal.data = _on_demand_rows(payload["milestones"])
        if "youtube_url" in payload:
            _checked_url(payload["youtube_url"])
    elif "milestones" in payload and isinstance(payload["milestones"], list):
        cal.data = _sanitize_milestones(payload["milestones"], cal.data or [])
    if "youtube_url" in payload:
        cal.youtube_url = (payload.get("youtube_url") or "").strip()
    if "note" in payload:
        cal.note = (payload.get("note") or "").strip()
    db.commit()
    db.refresh(cal)
    return _cal_public(cal)


@router.delete("/admin/academic-calendar/{session}")
def admin_delete_calendar(session: str, db: Session = Depends(get_db), _=Depends(get_admin)):
    cal = _calendar(db, session)
    if not cal:
        raise HTTPException(404, "Calendar not found")
    db.delete(cal)
    db.commit()
    return {"ok": True}


@router.post("/admin/academic-calendar/{session}/reset")
def admin_reset_calendar(session: str, db: Session = Depends(get_db), _=Depends(get_admin)):
    """Restore a session's dates to the default template."""
    cal = _calendar(db, session)
    if not cal:
        raise HTTPException(404, "Calendar not found")
    if cal.session == ON_DEMAND:
        raise HTTPException(400, "On Demand has no template. Edit its dates or delete the calendar.")
    cal.data = default_milestones(cal.session_type, cal.year)
    db.commit()
    db.refresh(cal)
    return _cal_public(cal)


def _sanitize_milestones(incoming, existing):
    """Keep the canonical milestone set/order; accept only date fields from the client."""
    by_key = {m.get("key"): m for m in incoming if isinstance(m, dict)}
    ex_by_key = {m.get("key"): m for m in existing}
    out = []
    for meta in MILESTONES:
        k = meta["key"]
        src = by_key.get(k, ex_by_key.get(k, {}))
        out.append({
            "key": k,
            "title": meta["title"],
            "subtitle": (src.get("subtitle") or ex_by_key.get(k, {}).get("subtitle") or meta["subtitle"]),
            "kind": meta["kind"],
            "date": _clean_date(src.get("date")),
            "end_date": _clean_date(src.get("end_date")) if meta["kind"] == "window" else None,
            "hall_ticket": _clean_date(src.get("hall_ticket")) if meta["kind"] == "exam" else None,
            "date_label": (src.get("date_label") or ex_by_key.get(k, {}).get("date_label")),
            "video_url": (((src.get("video_url") or "").strip() or None)
                          if "video_url" in src else ex_by_key.get(k, {}).get("video_url")),
        })
    return out


def _clean_date(v):
    if not v:
        return None
    if _pd(v):
        return v
    return None


def _next_suggestion(db):
    """Suggest the next session to create (continues the April/October cadence)."""
    cals = db.query(AcademicCalendar).all()
    have = {c.session for c in cals}
    today = ist_today()
    # candidate order: upcoming April/October sessions not yet created
    cands = []
    for y in range(today.year, today.year + 4):
        for st in ("April", "October"):
            cands.append((st, y))
    for st, y in cands:
        lab = "%s %d" % (st, y)
        if lab not in have:
            # only suggest sessions whose exam month is the current month or later
            exam_month = 4 if st == "April" else 10
            if date(y, exam_month, 1) >= date(today.year, today.month, 1):
                return {"session_type": st, "year": y, "session": lab}
    return None
