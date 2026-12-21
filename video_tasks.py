# video_tasks.py — VIDEO TASK MANAGER
# Production manager (admin) -> teacher video tasks: assign with thumbnail + channel +
# deadline, teacher shoots & submits drive link, admin reviews (Approved / Editing Soon /
# Editing Done / Uploaded / Rejected+reshoot), stats + ranking + CSV report + student notify.
# v71: status history timeline, admin edit, auto One Shot (per subject chapters) aur
# Rapid Revision (per subject link) special tasks — no approval, progress tracking.
import json
import re
from datetime import datetime, timedelta

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Body
from threading import Lock
import time
from fastapi.responses import Response
from sqlalchemy.orm import Session
from sqlalchemy import text, or_, func

from database import get_db, engine
from security import get_admin, get_teacher
# v94: restricted sub-admin — /api/admin/* video endpoints bhi section guard se cover
from admin_routes import admin_section_guard as _admin_section_guard
from models import User, TeacherProfile, Notification, VideoChannel, VideoTask, VideoType, VideoTaskChapter, VideoTaskComment

router = APIRouter(prefix="/api", tags=["Video Task Manager"])

# ===== SELF-HEALING SCHEMA FIX (thumbnail_b64) =====
# Purane deploys mein video_tasks.thumbnail_b64 MySQL TEXT (64KB) bana tha — bada
# thumbnail dalte hi "Data too long for column" (error 1406) aata tha. main.py ke
# ensure_columns ke alawa YE FILE KHUD bhi import pe column MEDIUMTEXT kar deti hai,
# taaki sirf video_tasks.py deploy + restart karne se bhi permanent fix lag jaye.
# Idempotent (har boot pe run hota hai, same type pe no-op). SQLite pe skip.
def _ensure_thumbnail_column():
    try:
        if engine.dialect.name != "mysql":
            return
        with engine.connect() as conn:
            conn.execute(text("ALTER TABLE video_tasks MODIFY thumbnail_b64 MEDIUMTEXT"))
            conn.commit()
        print("[video_tasks] thumbnail_b64 ensured MEDIUMTEXT")
    except Exception as e:
        pass


_ensure_thumbnail_column()


def _ensure_vtype_column():
    """video_tasks.video_type column — purane deploys pe best-effort ADD COLUMN."""
    try:
        with engine.connect() as conn:
            conn.execute(text("ALTER TABLE video_tasks ADD COLUMN video_type VARCHAR(120) DEFAULT ''"))
            conn.commit()
        print("[video_tasks] video_type column added")
    except Exception as e:
        pass


_ensure_vtype_column()


def _ensure_proposal_slide_columns():
    for col in ("proposal_slide VARCHAR(600) DEFAULT ''", "proposal_slide_name VARCHAR(300) DEFAULT ''",
                "proposal_refs TEXT", "proposal_slides TEXT", "proposal_media_note VARCHAR(1000) DEFAULT ''"):
        try:
            with engine.connect() as conn:
                conn.execute(text("ALTER TABLE video_tasks ADD COLUMN " + col))
                conn.commit()
        except Exception:
            pass


_ensure_proposal_slide_columns()


def _ensure_vtype_scope_column():
    try:
        with engine.connect() as conn:
            conn.execute(text("ALTER TABLE video_types ADD COLUMN streaming_scope VARCHAR(12) DEFAULT 'both'"))
            conn.commit()
        print("[video_tasks] video_types.streaming_scope added")
    except Exception:
        pass


_ensure_vtype_scope_column()


def _ensure_special_columns():
    """v71 columns (kind/subject/status_history/last_link_at/admin_seen_at) +
    video_task_chapters table — purane deploys pe best-effort self-heal."""
    alters = [
        "ALTER TABLE video_tasks ADD COLUMN kind VARCHAR(20) DEFAULT 'normal'",
        "ALTER TABLE video_tasks ADD COLUMN is_old BOOLEAN DEFAULT 0",
        "ALTER TABLE video_tasks ADD COLUMN subject VARCHAR(160) DEFAULT ''",
        "ALTER TABLE video_tasks ADD COLUMN status_history TEXT NULL",
        "ALTER TABLE video_tasks ADD COLUMN last_link_at DATETIME NULL",
        "ALTER TABLE video_tasks ADD COLUMN admin_seen_at DATETIME NULL",
        "ALTER TABLE video_tasks ADD COLUMN weekly_quota INTEGER DEFAULT 0",
        "ALTER TABLE video_tasks ADD COLUMN weekly_day VARCHAR(12) DEFAULT ''",
        "ALTER TABLE video_tasks ADD COLUMN item_source VARCHAR(12) DEFAULT ''",
        "ALTER TABLE video_tasks ADD COLUMN streaming VARCHAR(20) DEFAULT ''",
        "ALTER TABLE video_tasks ADD COLUMN youtube_url VARCHAR(600) DEFAULT ''",
        "ALTER TABLE video_tasks ADD COLUMN yt_video_id VARCHAR(40) DEFAULT ''",
        "ALTER TABLE video_tasks ADD COLUMN yt_views INTEGER NULL",
        "ALTER TABLE video_tasks ADD COLUMN yt_views_at DATETIME NULL",
        "ALTER TABLE video_task_chapters ADD COLUMN edit_status VARCHAR(20) DEFAULT ''",
        "ALTER TABLE video_task_chapters ADD COLUMN changed_at DATETIME NULL",
        "ALTER TABLE video_task_chapters ADD COLUMN vintage VARCHAR(10) DEFAULT ''",
        "ALTER TABLE video_task_chapters ADD COLUMN review_status VARCHAR(20) DEFAULT ''",
        "ALTER TABLE video_task_chapters ADD COLUMN review_note VARCHAR(600) DEFAULT ''",
        "ALTER TABLE video_task_chapters ADD COLUMN reviewed_at DATETIME NULL",
        "ALTER TABLE video_task_chapters ADD COLUMN editor_id INTEGER NULL",
        "ALTER TABLE video_task_chapters ADD COLUMN graphics_id INTEGER NULL",
        "ALTER TABLE video_task_chapters ADD COLUMN assigned_at DATETIME NULL",
        "ALTER TABLE video_task_chapters ADD COLUMN edit_state VARCHAR(20) DEFAULT ''",
        "ALTER TABLE video_task_chapters ADD COLUMN edited_link VARCHAR(600) DEFAULT ''",
        "ALTER TABLE video_task_chapters ADD COLUMN editing_started_at DATETIME NULL",
        "ALTER TABLE video_task_chapters ADD COLUMN edited_at DATETIME NULL",
        "ALTER TABLE video_task_chapters ADD COLUMN gfx_state VARCHAR(20) DEFAULT ''",
        "ALTER TABLE video_task_chapters ADD COLUMN thumbnail_link VARCHAR(600) DEFAULT ''",
        "ALTER TABLE video_task_chapters ADD COLUMN thumb_refs TEXT NULL",
        "ALTER TABLE video_task_chapters ADD COLUMN deadline DATETIME NULL",
        "ALTER TABLE video_task_chapters ADD COLUMN editing_progress INTEGER DEFAULT 0",
        "ALTER TABLE video_task_chapters ADD COLUMN progress_note VARCHAR(400) DEFAULT ''",
        "ALTER TABLE video_task_chapters ADD COLUMN qc_status VARCHAR(20) DEFAULT ''",
        "ALTER TABLE video_task_chapters ADD COLUMN qc_note VARCHAR(600) DEFAULT ''",
        "ALTER TABLE video_task_chapters ADD COLUMN edit_review_status VARCHAR(20) DEFAULT ''",
        "ALTER TABLE video_task_chapters ADD COLUMN edit_review_note VARCHAR(600) DEFAULT ''",
        "ALTER TABLE video_task_chapters ADD COLUMN edit_reviewer_name VARCHAR(160) DEFAULT ''",
        "ALTER TABLE video_task_chapters ADD COLUMN edit_review_rating INTEGER NULL",
        "ALTER TABLE video_task_chapters ADD COLUMN qc_revision INTEGER DEFAULT 0",
        "ALTER TABLE video_task_chapters ADD COLUMN lifecycle VARCHAR(30) DEFAULT ''",
        "ALTER TABLE video_task_chapters ADD COLUMN editor_inherited BOOLEAN DEFAULT 0",
        "ALTER TABLE video_task_chapters ADD COLUMN event_log TEXT NULL",
        "ALTER TABLE video_task_chapters ADD COLUMN youtube_url VARCHAR(600) DEFAULT ''",
        "ALTER TABLE video_task_chapters ADD COLUMN yt_video_id VARCHAR(40) DEFAULT ''",
        "ALTER TABLE video_task_chapters ADD COLUMN upload_date DATETIME NULL",
        "ALTER TABLE video_task_chapters ADD COLUMN upload_remarks TEXT NULL",
        "ALTER TABLE video_task_chapters ADD COLUMN uploaded_at DATETIME NULL",
        "ALTER TABLE video_task_chapters ADD COLUMN published_at DATETIME NULL",
        "ALTER TABLE video_task_chapters ADD COLUMN youtuber_id INTEGER NULL",
        "ALTER TABLE video_tasks ADD COLUMN project_editor_id INTEGER NULL",
        "ALTER TABLE video_tasks ADD COLUMN vintage VARCHAR(10) DEFAULT ''",
        "ALTER TABLE video_tasks ADD COLUMN collab_teacher_ids TEXT NULL",
        "ALTER TABLE video_tasks ADD COLUMN collab_verified TEXT NULL",
        "ALTER TABLE video_tasks ADD COLUMN collab_not_completed TEXT NULL",
        "ALTER TABLE video_tasks ADD COLUMN submitted_by INTEGER NULL",
        "ALTER TABLE video_tasks ADD COLUMN submitted_by_role VARCHAR(30) DEFAULT ''",
        "ALTER TABLE video_tasks ADD COLUMN submitted_by_name VARCHAR(160) DEFAULT ''",
        "ALTER TABLE video_tasks ADD COLUMN chapter_excludes TEXT NULL",
        # WhatsApp-style per-message task attach: kis task ke baare me ye message hai
        "ALTER TABLE video_task_comments ADD COLUMN ref_task_id INTEGER NULL",
    ]
    for ddl in alters:
        try:
            with engine.connect() as conn:
                conn.execute(text(ddl))
                conn.commit()
            print("[video_tasks] special column added:", ddl.split("ADD COLUMN")[1].split()[0])
        except Exception:
            pass
    try:
        VideoTaskChapter.__table__.create(engine, checkfirst=True)
        print("[video_tasks] video_task_chapters table ready")
    except Exception as e:
        pass


_ensure_special_columns()

DEFAULT_CHANNELS = [
    "Manish Verma Official - Main Channel",
    "Manish Verma",
    "MVS Science",
    "MVS Commerce",
    "MVS Arts",
    "MVS Class 10th",
    "Manish Verma Shorts",
    "Dignity",
    "Dignity 11th & 12th",
]

DEFAULT_TYPES = ["Short Video", "Long Video", "One Shot Video", "Strategy Video"]

REVIEW_ACTIONS = ("approved", "editing_soon", "editing_done", "uploaded", "rejected", "reshoot")

# ---- Lifecycle buckets (single source of truth for stat cards) ----
# Har task in teeno me se EXACTLY ek bucket me girta hai, taaki
# COMPLETED + APPROVAL-PENDING + PENDING = TOTAL hamesha reconcile ho.
VT_COMPLETED_STATUSES = {"approved", "editing_soon", "editing_done", "uploaded"}
VT_OPEN_STATUSES = {"assigned", "reshoot", "rejected"}  # teacher ko abhi kaam karna hai

# Chapter-level production status (admin/production team set karti hai):
# link lagte hi chapter "editing_soon" (editing karwani hai) — phir admin
# "editing_done" (edited rakhi hai) -> "uploaded" (upload ho gayi) karta hai.
CHAPTER_EDIT_STATUSES = ("editing_soon", "editing_done", "uploaded")


def _ch_status(c):
    """Chapter ka logical production status — purana data (edit_status khali)
    link wale rows pe 'editing_soon' mana jata hai."""
    es = (getattr(c, "edit_status", "") or "").strip()
    if es in CHAPTER_EDIT_STATUSES:
        return es
    return "editing_soon" if (c.link or "").strip() else ""


def _ch_review(c):
    """Project-video approval state: 'pending' | 'approved' | 'changes' | ''.
    Legacy rows (link present, review_status khali) approved maane jaate hain, taaki
    approval-system aane par purane project 0% pe reset na ho."""
    rs = (getattr(c, "review_status", "") or "").strip()
    if rs in ("pending", "approved", "changes"):
        return rs
    return "approved" if (c.link or "").strip() else ""


def _ch_approved(c):
    return _ch_review(c) == "approved"


# ====================================================================================
#  CANONICAL CHAPTER LIFECYCLE  — single source of truth for a project chapter's state.
#  Reuses the normal VideoTask vocabulary so Admin/PM/Editor/Teacher/YouTuber all agree.
#  `chapter.lifecycle` (once set) wins; otherwise we DERIVE it conservatively from the
#  legacy fields so existing data keeps working (no reset, backward compatible).
# ====================================================================================
CHAPTER_STATES = [
    "awaiting_creator", "pm_review", "changes_required", "approved",
    "editor_assigned", "editing", "editing_paused",
    "qc_pending", "qc_changes", "ready_for_youtube",
    "uploaded", "completed",
]
CHAPTER_STATE_LABELS = {
    "awaiting_creator": "Awaiting recording", "pm_review": "PM review",
    "changes_required": "Changes requested", "approved": "Approved — assign editor",
    "editor_assigned": "Editing soon", "editing": "Editing in progress",
    "editing_paused": "Editing paused", "qc_pending": "QC pending",
    "qc_changes": "QC changes requested", "ready_for_youtube": "Ready for YouTube",
    "uploaded": "Uploaded", "completed": "Completed",
}
# legal "forward/back" moves — used to reject impossible jumps (admin override bypasses)
CHAPTER_TRANSITIONS = {
    "awaiting_creator": {"pm_review"},
    "pm_review": {"approved", "changes_required"},
    "changes_required": {"pm_review"},
    "approved": {"editor_assigned", "pm_review"},
    "editor_assigned": {"editing", "approved"},
    "editing": {"editing_paused", "qc_pending"},
    "editing_paused": {"editing", "qc_pending"},
    "qc_pending": {"qc_changes", "ready_for_youtube"},
    "qc_changes": {"editing", "qc_pending"},
    "ready_for_youtube": {"uploaded", "qc_pending"},
    "uploaded": {"completed", "ready_for_youtube"},
    "completed": set(),
}


def _chapter_thumb_satisfied(c):
    """A chapter's thumbnail obligation is MET: either a thumbnail isn't part of its pipeline,
    or a FINAL thumbnail exists AND it is genuinely finalised (PM-approved / credited / uploaded
    directly). Mirrors production_routes._chap_thumb_required + _chapter_thumb_ready so the read
    side and the publish gate agree. Used to self-heal a chapter stuck on 'Waiting for Thumbnail'
    after its thumbnail was already approved."""
    final = bool((getattr(c, "thumbnail_link", "") or "").strip())
    required = bool(getattr(c, "graphics_id", None) or final
                    or (getattr(c, "thumb_refs", "") or "").strip()
                    or (getattr(c, "thumb_instructions", "") or "").strip()
                    or (getattr(c, "thumb_candidates", "") or "").strip())
    if not required:
        return True
    if not final:
        return False
    gfx = (getattr(c, "gfx_state", "") or "")
    return bool(gfx in ("done", "approved") or getattr(c, "thumb_direct", False)
                or (getattr(c, "thumb_credited_by", "") or "") or getattr(c, "thumb_approved_at", None))


def _chapter_lifecycle(c):
    """THE read function: canonical lifecycle for a chapter. Stored value wins; else
    derive conservatively from legacy fields (never move forward on ambiguous data)."""
    lc = (getattr(c, "lifecycle", "") or "").strip()
    if lc in CHAPTER_STATES:
        # SELF-HEAL: a chapter HELD at 'qc_pending' with QC approved must advance to
        # ready_for_youtube the instant its thumbnail obligation is satisfied (or there is no
        # thumbnail in its pipeline). Without this, a thumbnail that was approved but missed the
        # publish-gate recompute (older rows, partial writes, out-of-order approvals) leaves the
        # card stuck on "Waiting for Thumbnail" forever. Reading corrects it for every portal.
        if lc == "qc_pending" and (getattr(c, "qc_status", "") or "") == "approved" \
                and not (getattr(c, "youtube_url", "") or "").strip() \
                and _chapter_thumb_satisfied(c):
            return "ready_for_youtube"
        return lc
    link = (getattr(c, "link", "") or "").strip()
    rs = (getattr(c, "review_status", "") or "").strip()
    es = (getattr(c, "edit_state", "") or "").strip()
    qc = (getattr(c, "qc_status", "") or "").strip()
    est = (getattr(c, "edit_status", "") or "").strip()
    yt = (getattr(c, "youtube_url", "") or "").strip()
    if yt:
        return "completed" if getattr(c, "published_at", None) else "uploaded"
    if est == "uploaded":
        return "uploaded"
    if not link:
        return "awaiting_creator"
    if rs == "pending":
        return "pm_review"
    if rs == "changes":
        return "changes_required"
    # rs == "approved"  OR  legacy (link present, rs blank == approved)
    if es == "edited":
        if qc == "approved":
            return "ready_for_youtube"
        if qc == "changes":
            return "qc_changes"
        return "qc_pending"
    if es == "editing":
        return "editing"
    if es == "paused":
        return "editing_paused"
    if getattr(c, "editor_id", None):
        return "editor_assigned"
    return "approved"


def _chapter_lifecycle_label(c):
    return CHAPTER_STATE_LABELS.get(_chapter_lifecycle(c), "")


def _chap_event(c, kind, note="", actor=None):
    """Append a restart-safe timeline event to the chapter's event_log (JSON). When an actor
    (the acting user) is given, the event records WHO did it + their role, so the timeline can
    read 'Thumbnail changes requested by Suraj Yadav · Production Manager'."""
    try:
        log = json.loads(getattr(c, "event_log", "") or "[]")
        if not isinstance(log, list):
            log = []
    except Exception:
        log = []
    ev = {"at": _now_ist().strftime("%d %b %Y, %I:%M %p"),
          "kind": str(kind or "")[:60], "note": str(note or "")[:400]}
    if actor is not None:
        try:
            ev["by"] = (getattr(actor, "name", "") or "")[:120]
            ev["by_role"] = (getattr(actor, "role", "") or "")[:30]
        except Exception:
            pass
    log.append(ev)
    c.event_log = json.dumps(log[-120:])   # keep it bounded


def set_chapter_state(db, c, state, actor=None, note="", meta=None, force=False, event=True):
    """THE single transition function. Validates the move (unless force/admin override),
    sets the canonical lifecycle AND keeps legacy fields in sync (backward compatible),
    and records a timeline event. Idempotent: setting the same state is a no-op-ish."""
    state = (state or "").strip()
    if state not in CHAPTER_STATES:
        raise HTTPException(400, "Unknown chapter state: %s" % state)
    cur = _chapter_lifecycle(c)
    if cur != state and not force:
        allowed = CHAPTER_TRANSITIONS.get(cur, set())
        if state not in allowed:
            # admin override is allowed by callers passing force=True; otherwise reject
            raise HTTPException(400, "Illegal transition %s -> %s" % (cur, state))
    # ---- keep legacy fields consistent so EVERY old reader still works ----
    if state == "awaiting_creator":
        pass
    elif state == "pm_review":
        c.review_status = "pending"
    elif state == "changes_required":
        c.review_status = "changes"
        if note:
            c.review_note = note[:600]
    elif state == "approved":
        c.review_status = "approved"
        c.review_note = ""
        c.reviewed_at = _now_ist()
    elif state == "editor_assigned":
        c.review_status = "approved"
        if (getattr(c, "edit_state", "") or "") in ("", "assigned"):
            c.edit_state = "assigned"
    elif state == "editing":
        c.review_status = "approved"
        c.edit_state = "editing"
        c.qc_status = ""        # a fresh editing pass clears a prior QC-changes flag
    elif state == "editing_paused":
        c.edit_state = "paused"
    elif state == "qc_pending":
        c.edit_state = "edited"
        c.qc_status = "pending"
    elif state == "qc_changes":
        c.edit_state = "edited"
        c.qc_status = "changes"
        if note:
            c.qc_note = note[:600]
    elif state == "ready_for_youtube":
        c.edit_state = "edited"
        c.qc_status = "approved"
        c.edit_status = "editing_done"
    elif state == "uploaded":
        c.edit_status = "uploaded"
        if not getattr(c, "uploaded_at", None):
            c.uploaded_at = _now_ist()
    elif state == "completed":
        c.edit_status = "uploaded"
        if not getattr(c, "published_at", None):
            c.published_at = _now_ist()
    c.lifecycle = state
    if hasattr(c, "changed_at"):
        c.changed_at = _now_ist()
    if event and cur != state:
        _chap_event(c, state, note, actor=actor)
    return c


def _sync_project_editor(db, t, force_state_bump=True):
    """Whole-project editor inheritance (the CRITICAL bug fix).
    Every APPROVED chapter that has no EXPLICIT editor inherits the project editor and
    becomes actionable (editor_assigned). Explicit per-chapter assignments are NEVER
    overwritten. Safe to call repeatedly (idempotent)."""
    pe = getattr(t, "project_editor_id", None)
    if not pe:
        return 0
    n = 0
    chs = db.query(VideoTaskChapter).filter(VideoTaskChapter.task_id == t.id).all()
    for c in chs:
        lc = _chapter_lifecycle(c)
        # only chapters that are approved & waiting for an editor (or already inherited) qualify
        explicit = bool(getattr(c, "editor_id", None)) and not getattr(c, "editor_inherited", False)
        if explicit:
            continue  # respect an admin's deliberate per-chapter editor
        if lc == "approved" and not getattr(c, "editor_id", None):
            c.editor_id = pe
            c.editor_inherited = True
            if (getattr(c, "deadline", None) is None) and getattr(t, "deadline", None):
                c.deadline = t.deadline
            set_chapter_state(db, c, "editor_assigned", note="Inherited whole-project editor")
            n += 1
        elif getattr(c, "editor_inherited", False) and getattr(c, "editor_id", None) != pe and lc in (
                "editor_assigned",):
            # project editor was changed and this chapter hadn't started yet -> move it along
            c.editor_id = pe
            _chap_event(c, "reassigned", "Project editor updated")
            n += 1
    return n


def _recompute_special_completion(db, t):
    """Special/project task ki completion approval par tay hoti hai — jab har chapter
    APPROVED ho jaaye tabhi task 'submitted' (complete). Koi chapter changes/pending ho
    to task wapas open. Progress + admin notify ek hi jagah se consistent rehta hai."""
    if (getattr(t, "kind", "") or "") not in ("one_shot", "rapid_revision", "project"):
        return
    chs = db.query(VideoTaskChapter).filter(VideoTaskChapter.task_id == t.id).all()
    total = len(chs)
    approved = sum(1 for c in chs if _ch_approved(c))
    now = _now_ist()
    all_done = bool(total and approved == total)
    if all_done and t.status != "submitted":
        t.status = "submitted"
        t.submitted_at = now
        t.on_time = bool(t.deadline and now <= t.deadline)
        unit = {"one_shot": "chapters", "rapid_revision": "chapters",
                "project": "videos"}.get(t.kind, "items")
        _hist_add(t, "submitted", "All %d %s approved — %s" % (
            total, unit, "on time" if t.on_time else "delayed"))
        try:
            tp = _teacher_profile(db, t.teacher_id)
            uname = db.query(User).filter(User.id == tp.user_id).first() if tp else None
            if t.kind == "one_shot":
                label = "One Shot — %s" % t.subject
            elif t.kind == "project":
                label = t.title
            else:
                label = "Rapid Revision — %s" % t.subject
            for a in db.query(User).filter(User.role == "admin", User.is_active == True).all():
                _vt_notify(db, a.id, "%s Complete" % label,
                           '%s: all %d %s approved for "%s" (%s).'
                           % ((uname.name if uname else "A teacher"), total, unit, label,
                              "on time" if t.on_time else "delayed"))
        except Exception:
            pass
    elif (not all_done) and t.status == "submitted":
        # ek video wapas changes/pending — task dobara open
        t.status = "assigned"
        t.submitted_at = None
        t.on_time = None
        _hist_add(t, "progress", "Reopened — a video is pending review again (%d/%d approved)" % (approved, total))


def _do_chapter_review(db, cid, action, note=""):
    """Approve / send-back a single project video (shared by admin + PM). Mirrors the
    task approval flow: teacher submits a video -> PM/admin approves or asks for changes."""
    row = db.query(VideoTaskChapter).filter(VideoTaskChapter.id == int(cid or 0)).first()
    if not row:
        raise HTTPException(404, "Video not found")
    if not (row.link or "").strip():
        raise HTTPException(400, "No video has been submitted for this chapter yet")
    t = db.query(VideoTask).filter(VideoTask.id == row.task_id).first()
    if not t or (getattr(t, "kind", "") or "") not in ("one_shot", "rapid_revision", "project"):
        raise HTTPException(404, "Project not found")
    action = (action or "").strip().lower()
    note = (note or "").strip()[:600]
    now = _now_ist()
    subj = t.subject or t.title or "project"
    if action == "approve":
        set_chapter_state(db, row, "approved", note="Source video approved", force=True)
        # whole-project editor inheritance: if this project already has an editor, the freshly
        # approved chapter becomes actionable for that editor automatically (critical-bug fix).
        try:
            if getattr(t, "project_editor_id", None):
                _sync_project_editor(db, t)
        except Exception:
            pass
        _hist_add(t, "progress", '"%s" video approved' % row.title)
        try:
            tp = _teacher_profile(db, t.teacher_id)
            if tp and tp.user_id:
                _vt_notify(db, tp.user_id, "Project video approved",
                           'Your video for "%s" (%s) has been approved.' % (row.title, subj),
                           link=str(t.id))
        except Exception:
            pass
    elif action in ("changes", "reject"):
        if not note:
            raise HTTPException(400, "Add a short note on what needs to change")
        set_chapter_state(db, row, "changes_required", note=note, force=True)
        _hist_add(t, "progress", '"%s" video sent back for changes: %s' % (row.title, note))
        try:
            tp = _teacher_profile(db, t.teacher_id)
            if tp and tp.user_id:
                _vt_notify(db, tp.user_id, "Project video needs changes",
                           'Your video for "%s" (%s) needs changes: %s. Please re-submit from My Tasks.'
                           % (row.title, subj, note), link=str(t.id))
        except Exception:
            pass
    else:
        raise HTTPException(400, "Invalid action — use approve or changes")
    _recompute_special_completion(db, t)
    db.commit()
    chs = db.query(VideoTaskChapter).filter(VideoTaskChapter.task_id == t.id).all()
    total = len(chs)
    done = sum(1 for c in chs if _ch_approved(c))
    pending = sum(1 for c in chs if _ch_review(c) == "pending")
    return {"ok": True, "chapter_id": row.id, "review_status": _ch_review(row),
            "done": done, "pending": pending, "total": total,
            "pct": round(100 * done / total) if total else 0, "task_status": t.status}


def _subject_cls(subject):
    """'Physics 12' -> '12', 'Social Science 10' -> '10', 'Mathematics' -> '' —
    class filter ke liye display naam se class nikaalna."""
    m = re.search(r"(\d{1,2})\s*$", (subject or "").strip())
    if m and m.group(1) in ("10", "12"):
        return m.group(1)
    return ""

# =============================================================
# SPECIAL TASKS — One Shot (per subject, chapters auto) + Rapid Revision
# (per subject, ek link). Approval NAHI chahiye; teacher chapter/subject ke
# saamne link lagata hai, progress auto. Chapters syllabus manager (overrides
# included) se aate hain; fallback = teacher ke timetable ke topics. Jo subject
# abhi syllabus/timetable me nahi hai, wo baad me upload hote hi auto-sync ho
# jayega (har list call pe missing chapters add hote hain — links kabhi nahi
# hataye jaate).
# =============================================================
WEEK_DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
ONE_SHOT_DEADLINE = "2026-12-31T23:59"     # saare One Shot chapters ki deadline
RAPID_REVISION_DEADLINE = "2026-12-31T23:59"  # Rapid Revision (per subject) deadline

# normal task filter (special One Shot / Rapid Revision tasks lists/stats se bahar)
def _now_ist():
    # Railway server UTC pe chalta hai; portal IST me dikhana/compute karna hai.
    # Deadlines user-entered (IST-naive) hain — isliye "now" bhi IST-naive rakhte hain
    # taaki submitted-time display, on-time credit aur countdown sab consistent rahein.
    return datetime.utcnow() + timedelta(hours=5, minutes=30)


def _live_on_time(t):
    """on_time HAMESHA current deadline se compute — admin ne submission ke baad deadline
    aage kar di ho to stale stored value ki jagah nayi deadline maani jaaye. Submit nahi
    hui to stored value (None) hi lauta do."""
    st = getattr(t, "submitted_at", None)
    dl = getattr(t, "deadline", None)
    if st and dl:
        return bool(st <= dl)
    return t.on_time


NOT_SPECIAL = or_(VideoTask.kind == None, VideoTask.kind == "", VideoTask.kind == "normal")
# Teacher Task Manager ke saare admin/aggregate views SIRF teacher tasks dikhate hain.
# YouTuber tasks (creator_type='youtuber') alag "YouTuber Tasks" section me jaate hain —
# is filter se wo teacher manager me kabhi leak na karein. NULL/khaali = purana teacher task.
NOT_YOUTUBER = or_(VideoTask.creator_type == None, VideoTask.creator_type == "",
                   VideoTask.creator_type == "teacher")


def _hist(t):
    try:
        h = json.loads(getattr(t, "status_history", "") or "[]")
        return h if isinstance(h, list) else []
    except Exception:
        return []


def _hist_add(t, status, note=""):
    h = _hist(t)
    h.append({"s": status, "at": _now_ist().strftime("%Y-%m-%dT%H:%M"),
              "note": (note or "")[:300]})
    t.status_history = json.dumps(h)


def _hist_out(t):
    """Timeline modal ke liye [{s, at(nice), note}]. Purane tasks jinme history
    nahi hai, unke liye created_at/submitted_at/review se synthesize karo."""
    raw = _hist(t)
    if not raw:
        if t.created_at:
            raw.append({"s": "assigned", "at": t.created_at.strftime("%Y-%m-%dT%H:%M"),
                        "note": "Task assigned"})
        if t.submitted_at:
            raw.append({"s": "submitted", "at": t.submitted_at.strftime("%Y-%m-%dT%H:%M"),
                        "note": "Video link submitted" + (" — on time" if t.on_time else (" — delayed" if t.on_time is False else ""))})
        if t.reviewed and t.status not in ("assigned", "submitted"):
            raw.append({"s": t.status, "at": (t.updated_at or t.created_at or _now_ist()).strftime("%Y-%m-%dT%H:%M"),
                        "note": (t.review_remarks or "")[:300]})
    out = []
    for e in raw:
        at = e.get("at") or ""
        nice = at
        try:
            nice = datetime.strptime(at[:16], "%Y-%m-%dT%H:%M").strftime("%d %b %Y, %I:%M %p")
        except Exception:
            pass
        out.append({"s": e.get("s") or "", "at": nice, "note": e.get("note") or ""})
    return out


def _full_hist_out(db, t, events=None):
    """Complete status timeline for the teacher/admin Status-History modal.

    Uses the SAME source as the production portal — production_core.timeline_out,
    which merges ProductionEvent rows (editor assigned, editing soon, verify,
    approved, uploaded, etc.) with the legacy status_history JSON, sorted & de-duped.
    So the teacher now sees the full journey, not just 'Submitted'.

    Falls back to the legacy _hist_out synthesis if no timeline is available.
    Row shape: {s, label, at, note} — `label` is the humanized text; `s` is a
    coarse code used only for the dot colour on the client.
    """
    try:
        import production_core as pc
        tl = pc.timeline_out(db, t, events=events) or []
    except Exception:
        tl = []
    if not tl:
        return _hist_out(t)
    # production event / lifecycle state -> the client's known dot-colour codes
    _GREEN = {
        "teacher_submitted": "submitted", "youtuber_submitted": "submitted",
        "creator_submitted": "submitted", "edited_video_submitted": "submitted",
        "revision_submitted": "submitted", "submitted": "submitted",
        "approved": "approved", "qc_approved": "approved", "thumbnail_approved": "approved",
        "editing_completed": "editing_done", "editing_done": "editing_done",
        "uploaded": "uploaded", "completed": "uploaded", "ready_for_youtube": "uploaded",
    }
    _RED = {
        "rejected": "rejected", "reshoot_required": "rejected", "reshoot": "rejected",
        "changes_requested": "rejected", "qc_changes": "rejected", "changes": "rejected",
    }
    out = []
    for e in tl:
        ev = (e.get("event") or "").strip()
        nw = (e.get("new") or "").strip()
        s = (_GREEN.get(ev) or _GREEN.get(nw) or _RED.get(ev) or _RED.get(nw) or "")
        out.append({"s": s, "label": e.get("label") or "",
                    "at": e.get("at") or "", "note": e.get("note") or ""})
    return out


def _teacher_subject_list(db, tp):
    """Teacher ke (subject, class) pairs — subject_classes pehle, flat subjects fallback."""
    out, seen = [], set()
    for sc in (tp.subject_classes or []):
        try:
            nm = (sc.get("subject") or "").strip()
            cl = str(sc.get("class") or "").strip()
        except Exception:
            continue
        if nm and (nm.lower(), cl) not in seen:
            seen.add((nm.lower(), cl))
            out.append((nm, cl))
    if not out:
        for nm in (tp.subjects or []):
            nm = (nm or "").strip()
            if nm and (nm.lower(), "") not in seen:
                seen.add((nm.lower(), ""))
                out.append((nm, ""))
    return out


import re as _crashre
_CC_NONCHAP = _crashre.compile(r"\b(subjective test|objective test|test|tma|assignment|pyq|practical|project|viva)\b", _crashre.I)


def crash_norm_key(t):
    """Chapter naam ka normalized key — 'L-1. Basics of Computer' aur 'Chapter 1 - Basics
    of Computer' dono ka same key (duplicate merge ke liye)."""
    s = (t or "").lower()
    s = _crashre.sub(r"^\s*l[-\s]*\d+[\.\s):-]*", "", s)
    s = _crashre.sub(r"^\s*chapter\s*\d+\s*[-\u2013:.\s]*", "", s)
    s = _crashre.sub(r"^\s*unit\s*\d+\s*[-\u2013:.\s]*", "", s)
    s = _crashre.sub(r"^\s*t[-\s]*\d+[\.\s):-]*", "", s)
    s = _crashre.sub(r"\b(of|the|and|to|a|an|introduction|for|in)\b", " ", s)
    s = _crashre.sub(r"[^a-z0-9]", "", s)
    return s


def crash_clean_chapters(titles):
    """Crash course chapter list saaf — tests/assignments hatao, duplicate chapters
    (L-1 vs Chapter 1, same naam) merge karo. Pehla occurrence rakhta hai."""
    out = []
    seen = set()
    for t in (titles or []):
        t = (t or "").strip()
        if not t or _CC_NONCHAP.search(t):
            continue
        k = crash_norm_key(t)
        if not k or k in seen:
            continue
        seen.add(k)
        out.append(t)
    return out


def _chapters_for(db, tid, name, cls, scope="", group=""):
    """([chapter titles], source). Syllabus manager (admin overrides included)
    -> timetable topics -> [] (baad me auto-sync). Display naam is function ka
    kaam nahi — wo caller stable banata hai.
    scope: '' / 'all' = saare chapters; 'pe' = sirf Public Exam chapters;
    'tma' = sirf TMA chapters (kind flag syllabus manager se aata hai).
    group: '' / 'all' = sab; 'chapters' = sirf book chapters (no L-...);
    'categories' = sirf grammar/writing/reading topics (no T-...). Language
    subjects me ye do alag dikhane ke liye (baaki subjects me sab L- hote hain,
    to 'chapters' sab de deta hai — koi asar nahi)."""
    from subjects_registry import canon_subject, squash
    import syllabus_routes as SR
    import syllabus_data as SD
    from models import Timetable
    scope = (scope or "").strip().lower()
    if scope not in ("pe", "tma"):
        scope = ""
    group = (group or "").strip().lower()
    if group not in ("chapters", "categories"):
        group = ""
    # ---- code resolution for a given class (AvailableSubject -> registry -> name map) ----
    def _code_in(_lv):
        _c = None
        # AUTHORITATIVE: (class_level, exact name) from the DB subject list — unambiguous
        # even when the same name exists in both classes (Painting 225 vs 332).
        try:
            from models import AvailableSubject as _AVS
            _av = db.query(_AVS).filter(_AVS.class_level == _lv, _AVS.name == name).first()
            if _av and _av.code:
                _c = _av.code
        except Exception:
            _c = None
        if not _c:
            try:
                r = canon_subject(name, _lv)
                if r and r.get("code"):
                    _c = r["code"]
            except Exception:
                pass
        if not _c:
            try:
                _c = SR.subject_code_for_name(db, _lv, name)
            except Exception:
                _c = None
        return _c

    # Class pata ho (ya subject naam me "10"/"12" ho) to SIRF usi class ka syllabus — doosri class
    # ke chapters kabhi merge nahi. Agar naam me class laga ho ("Home Science 10") to class nikaal
    # lo AUR naam saaf kar do (warna "Home Science 10" subject-code lookup me match nahi karta).
    _lv_name = _class_level(name)
    if _lv_name:
        _cn = re.sub(r"\s*(?:class\s*)?(?:10|12)\s*$", "", name, flags=re.I).strip()
        if _cn:
            name = _cn
    lv0 = _class_level(cls) or _lv_name
    if lv0:
        levels = [lv0]
    else:
        # BUG FIX (bulletproof): class bataye bina, GALAT class ka chapter kabhi mat do. Pehle yahan
        # ["12","10"] tha -> class khaali hone par CHUPCHAAP Class 12 ke chapters aa jaate the (jaise
        # "Home Science 10" project me Class 12 ke lessons). Ab:
        #   - subject SIRF ek class me hai -> wahi class lo (unambiguous, e.g. sirf-10 ya sirf-12 subject)
        #   - subject DONO class (10 & 12) me same naam se hai (Home Science, Painting, Economics,
        #     Psychology, Business Studies, Accountancy, DEO...) -> AMBIGUOUS: koi chapter mat do,
        #     caller/admin class chune. Isse kabhi doosri class ke chapters leak nahi honge.
        _present = [lv for lv in ("10", "12") if _code_in(lv)]
        if len(_present) == 1:
            levels = _present
        elif len(_present) >= 2:
            return [], "ambiguous"
        else:
            levels = ["12", "10"]   # registry me kahin nahi -> purana timetable fallback chale
    for lv in levels:
        code = _code_in(lv)
        if not code:
            continue
        subj = SR.get_subject(db, lv, code)
        if not subj:
            continue
        try:
            rows = SD.chapter_master(subj)
        except Exception:
            rows = []
        titles = []
        had_any = False
        for r in rows:
            no, ti = str(r.get("no") or "").strip(), (r.get("title") or "").strip()
            if not ti:
                continue
            had_any = True
            if scope and (r.get("kind") or "").strip().lower() != scope:
                continue   # PE/TMA scope — sirf wahi chapters
            _isT = str(no).upper().startswith("T-")
            if group == "chapters" and _isT:
                continue   # sirf book chapters (grammar/writing/reading chhodo)
            if group == "categories" and not _isT:
                continue   # sirf grammar/writing/reading topics
            titles.append(ti if (not no or ti[:1].isdigit()) else (no + ". " + ti))
        if titles:
            return titles, "syllabus"
        if had_any and (scope or group):
            return [], "syllabus"   # chapters hain par is scope/group me koi nahi — fallback mat jao
    # fallback: timetable ke distinct topics (teacher + subject)
    try:
        sq = squash(name)
        lv_want = _class_level(cls)
        tops, seen_t = [], set()
        for r in db.query(Timetable).filter(Timetable.teacher_id == tid,
                                            Timetable.is_active == True).all():
            if squash(r.subject or "") != sq:
                continue
            if lv_want:
                rl = _class_level(getattr(r, "class_name", ""))
                if rl and rl != lv_want:
                    continue  # doosri class ka period — merge bilkul nahi
            tp2 = (r.topic or "").strip()
            if tp2 and tp2.lower() not in seen_t:
                seen_t.add(tp2.lower())
                tops.append(tp2)
        if tops:
            return tops[:60], "timetable"
    except Exception:
        pass
    return [], "pending"


def _class_level(cl):
    """'Class 12' / '12' / 'XII' → '12'; samajh na aaye to ''."""
    try:
        import syllabus_routes as SR
        lv = SR.class_level_from_name(cl)
        if lv in ("10", "12"):
            return lv
    except Exception:
        pass
    d = re.sub(r"\D", "", str(cl or ""))
    return d if d in ("10", "12") else ""


def _stable_subject_display(nm, cl):
    """HAMESHA stable display naam: class pata ho to 'Physics 12' / 'Physics 10'.
    Baad me doosri class add/remove hone pe bhi naam WAHY rehta hai — isi se
    duplicate/merge task ka jad kaaran khatam hota hai."""
    from subjects_registry import canon_display
    base = (canon_display(nm, cl or None) or "").strip() or (nm or "").strip()
    lv = _class_level(cl)
    return ("%s %s" % (base, lv)).strip() if lv else base


def _legacy_subject_names(nm, cl, display):
    """Purane naam formats (v71: plain 'Physics' ya 'Physics · Class 12') —
    self-heal rename ke candidates; naya stable naam isme shamil nahi."""
    from subjects_registry import canon_display
    base = (canon_display(nm, cl or None) or "").strip() or (nm or "").strip()
    lv = _class_level(cl)
    cands = {base}
    if lv:
        cands.add("%s · Class %s" % (base, lv))
    cands.discard(display)
    return [c for c in cands if c]


def _subj_ident(name, cls):
    """Class-AWARE, alias-robust identity for special-task subjects.
    Registry code mile -> 'c<code>'; warna alias-expand+squash+class-digits.
    'Maths 10'=='Mathematics 10'; Mathematics 10 != Mathematics 12."""
    base = re.sub(r"(?i)\bclass\b", " ", str(name or ""))
    c = re.sub(r"[^0-9]", "", str(cls or ""))
    try:
        from subjects_registry import canon_subject, squash, _expand_words
        r = canon_subject(base, cls or None)
        if r and r.get("code"):
            return "c" + r["code"]
        return squash(_expand_words(base)) + "|" + c
    except Exception:
        return re.sub(r"[^a-z0-9]", "", base.lower()) + "|" + c


def _special_subject_names(db, tp, subs):
    out, seen = [], set()
    for nm, cl in subs:
        dn = _stable_subject_display(nm, cl)
        ident = _subj_ident(nm, cl)
        if dn and ident not in seen:
            seen.add(ident)
            out.append((nm, cl, dn))
    return out

def _dl(val):
    return datetime.strptime(val, "%Y-%m-%dT%H:%M")


def _norm_ch(s):
    return re.sub(r"\s+", " ", (s or "")).strip().lower()


def _excludes_get(t):
    """Set of normalized chapter titles the PM/admin deliberately removed."""
    try:
        v = json.loads(getattr(t, "chapter_excludes", "") or "[]")
        return set(x for x in v if isinstance(x, str))
    except Exception:
        return set()


def _excludes_save(t, s):
    try:
        t.chapter_excludes = json.dumps(sorted(s))
    except Exception:
        t.chapter_excludes = "[]"


def _sync_chapters(db, t, titles):
    """Missing chapter rows add karo (jo hain unhe — khaas kar jinme link hai — kabhi
    chhedo nahi). Manually-removed chapters (chapter_excludes) ko kabhi wapas add mat
    karo — warna PM/admin ka delete refresh pe undo ho jata tha. True agar kuch badla."""
    excl = _excludes_get(t)
    existing = { _norm_ch(c.title) for c in
                 db.query(VideoTaskChapter).filter(VideoTaskChapter.task_id == t.id).all() }
    changed = False
    sort = len(existing)
    for ti in titles:
        n = _norm_ch(ti)
        if n in existing or n in excl:
            continue
        db.add(VideoTaskChapter(task_id=t.id, title=ti.strip()[:300], sort=sort))
        sort += 1
        changed = True
    return changed


def _tma_titles_for(db, tid, name, cls):
    """(titles, ok) — syllabus ke SIRF TMA chapters; ok True tabhi jab subject ka
    syllabus resolve ho (timetable fallback pe kind pata nahi — wahan prune skip)."""
    titles, src = _chapters_for(db, tid, name, cls, "tma")
    return titles, (src == "syllabus")


def _prune_tma(db, t, tma_titles):
    """v92: special tasks se TMA chapters hatao — sirf Public Examination chapters
    shoot karne hain. Custom (syllabus se bahar ke) titles chhuwe nahi jaate —
    sirf wo rows hat ti hain jo syllabus ke TMA list se exact match karti hain."""
    tset = {x.strip().lower() for x in tma_titles if (x or "").strip()}
    if not tset:
        return False
    rows = (db.query(VideoTaskChapter)
            .filter(VideoTaskChapter.task_id == t.id).all())
    hit = [c for c in rows if (c.title or "").strip().lower() in tset]
    if not hit:
        return False
    _purge_feedback_and_briefs(db, chapter_ids=[c.id for c in hit])   # FK-safe: clear chapter-scoped rows first
    for c in hit:
        db.delete(c)
    _hist_add(t, "edited",
              "Chapters trimmed to Public Examination only — %d TMA chapter(s) removed"
              % len(hit))
    return True


def _pe_sync_prune(db, t, tid, name, cls):
    """v92: task ke chapters PE-only banao — missing PE chapters add + TMA rows prune.
    Return None = syllabus resolve nahi hua (caller apne fallback pe jaye);
    True/False = PE scope apply hua, kuch badla ya nahi."""
    pe_titles, pe_src = _chapters_for(db, tid, name, cls, "pe")
    if pe_src != "syllabus" or not pe_titles:
        return None
    changed = _sync_chapters(db, t, pe_titles)
    tma_titles, tma_ok = _tma_titles_for(db, tid, name, cls)
    if tma_ok and _prune_tma(db, t, tma_titles):
        changed = True
    return changed


def _display_base_cls(display):
    """'Physics 12' -> ('Physics', '12'); class na ho to ('Physics', '')."""
    subj = (display or "").strip()
    cls = _subject_cls(subj)
    base = re.sub(r"\s*\d{1,2}\s*$", "", subj).strip() if cls else subj
    return base, cls


def _find_special_by_ident(db, tid, kind, want_ident):
    """SPAM-FIX: exact subject-string match ke alawa NORMALIZED IDENTITY se bhi
    existing active task dhoondho. Canonical naam thoda drift kar jaye (spacing,
    alias, '&' vs 'and') to exact '==' match fail ho jata tha -> har poll naya
    task ban-ke-merge hota tha aur same notification baar-baar phone par jaata tha.
    Identity (class-aware, alias-robust) se match karke us ek hi task ko reuse
    karte hain -> dobara create/notify kabhi nahi. Cancelled tasks ignore (delete
    stick kare)."""
    if not want_ident:
        return None
    for t in (db.query(VideoTask)
              .filter(VideoTask.teacher_id == tid, VideoTask.kind == kind,
                      VideoTask.cancelled.isnot(True))
              .order_by(VideoTask.id.asc()).all()):
        if _subj_ident(*_display_base_cls(t.subject)) == want_ident:
            return t
    return None


def _tagged_chapters_for(db, name, cls):
    """([{title, kind}], source) — syllabus chapter master PE/TMA tag ke saath,
    _chapters_for jaisi hi resolution + title format. Resolve na ho to ([], '')."""
    from subjects_registry import canon_subject
    import syllabus_routes as SR
    import syllabus_data as SD
    def _code_in(_lv):
        _c = None
        try:
            from models import AvailableSubject as _AVS
            _av = db.query(_AVS).filter(_AVS.class_level == _lv, _AVS.name == name).first()
            if _av and _av.code:
                _c = _av.code
        except Exception:
            _c = None
        if not _c:
            try:
                r = canon_subject(name, _lv)
                if r and r.get("code"):
                    _c = r["code"]
            except Exception:
                pass
        if not _c:
            try:
                _c = SR.subject_code_for_name(db, _lv, name)
            except Exception:
                _c = None
        return _c
    # naam me class laga ho to nikaalo + naam saaf karo
    _lv_name = _class_level(name)
    if _lv_name:
        _cn = re.sub(r"\s*(?:class\s*)?(?:10|12)\s*$", "", name, flags=re.I).strip()
        if _cn:
            name = _cn
    lv0 = _class_level(cls) or _lv_name
    if lv0:
        levels = [lv0]
    else:
        # ambiguity guard: dono class me same naam -> galat class guess mat karo (no wrong chapters)
        _present = [lv for lv in ("10", "12") if _code_in(lv)]
        if len(_present) == 1:
            levels = _present
        elif len(_present) >= 2:
            return [], "ambiguous"
        else:
            levels = ["12", "10"]
    for lv in levels:
        code = _code_in(lv)
        if not code:
            continue
        subj = SR.get_subject(db, lv, code)
        if not subj:
            continue
        try:
            rows = SD.chapter_master(subj)
        except Exception:
            rows = []
        out = []
        for r in rows:
            no, ti = str(r.get("no") or "").strip(), (r.get("title") or "").strip()
            if not ti:
                continue
            out.append({
                "title": ti if (not no or ti[:1].isdigit()) else (no + ". " + ti),
                "kind": (r.get("kind") or "").strip().upper()})
        if out:
            return out, "syllabus"
    return [], ""


def _dedupe_special(db, teacher_id, kind):
    """Same teacher+kind+subject ke duplicate tasks self-heal merge (kahin purana
    bug ya double-create ho to bhi): sabse purana task rakho, baaki ke chapters
    move karke (link wale preserve) task delete. History bhi merge hoti hai."""
    def _nk(x):
        # v186: shared class-aware alias-robust identity (Maths 10 == Mathematics 10;
        # Mathematics 10 != Mathematics 12). Duplicate cards permanent khatam.
        return _subj_ident(*_display_base_cls(x))
    def _tk(s):
        return re.sub(r"\s+", " ", (s or "")).strip().lower()
    tasks = (db.query(VideoTask)
             .filter(VideoTask.teacher_id == teacher_id, VideoTask.kind == kind)
             .order_by(VideoTask.created_at.asc(), VideoTask.id.asc()).all())
    groups = {}
    for t in tasks:
        groups.setdefault(_nk(t.subject), []).append(t)
    changed = False
    for _k, grp in groups.items():
        if len(grp) < 2:
            continue
        # Prefer a visible (non-cancelled) task as the survivor so a stale cancelled
        # duplicate can never hide a legitimately active One Shot / Rapid Revision.
        # If every task in the group is cancelled (deliberately deleted), it stays deleted.
        keep = next((x for x in grp if not getattr(x, "cancelled", False)), grp[0])
        extras = [x for x in grp if x is not keep]
        existing = { _tk(c.title): c for c in
                     db.query(VideoTaskChapter)
                     .filter(VideoTaskChapter.task_id == keep.id).all() }
        for extra in extras:
            for c in (db.query(VideoTaskChapter)
                      .filter(VideoTaskChapter.task_id == extra.id).all()):
                key = _tk(c.title)
                tgt = existing.get(key)
                if tgt is None:
                    c.task_id = keep.id
                    existing[key] = c
                else:
                    if (c.link or "").strip() and not (tgt.link or "").strip():
                        tgt.link, tgt.submitted_at = c.link, c.submitted_at
                    _purge_feedback_and_briefs(db, chapter_ids=[c.id])   # FK-safe before dropping the dup chapter
                    db.delete(c)
            if (getattr(extra, "last_link_at", None) or datetime.min) > \
               (getattr(keep, "last_link_at", None) or datetime.min):
                keep.last_link_at = extra.last_link_at
            # timelines merge — purane task ki history bhi survive kare
            mh = { (h.get("s"), h.get("at"), h.get("note")): h for h in _hist(keep) }
            for h in _hist(extra):
                mh.setdefault((h.get("s"), h.get("at"), h.get("note")), h)
            merged = sorted(mh.values(), key=lambda h: h.get("at") or "")
            keep.status_history = json.dumps(merged)
            db.delete(extra)
            _hist_add(keep, "edited", "Duplicate task merged automatically")
            changed = True
        # merged card ka naam canonical stable display pe le aao
        try:
            _b, _c = _display_base_cls(keep.subject)
            _disp = _stable_subject_display(_b, _c)
            if _disp and _disp != keep.subject:
                keep.subject = _disp
                keep.title = ("One Shot — %s (All Chapters)" if kind == "one_shot"
                              else "Rapid Revision — %s (All Chapters)") % _disp
        except Exception:
            pass
    return changed


def _ensure_kind_parity(db, tp, _defer=None):
    """v78: One Shot jis-jis subject ka hai, un sabka Rapid Revision bhi ho.
    Profile subjects baad me clear/change ho jayein to purane (orphan) One Shot
    tasks ke liye RR kabhi banta hi nahi tha (early return) — isliye admin
    monitor me One Shot 24 vs Rapid Revision 21 jaisa gap aa jata tha.
    Ye pass existing One Shot tasks se chalti hai (profile subjects pe depend
    nahi), idempotent hai — RR already ho to kuch nahi karti."""
    # active One Shot subjects only — a soft-deleted (cancelled) One Shot must not
    # spawn a Rapid Revision for a subject the PM/admin deliberately removed.
    os_subjects = [s for (s,) in db.query(VideoTask.subject)
                   .filter(VideoTask.teacher_id == tp.id, VideoTask.kind == "one_shot",
                           VideoTask.cancelled.isnot(True))
                   .distinct().all() if (s or "").strip()]
    if not os_subjects:
        return False
    # Rapid Revision idents INCLUDING cancelled — so a deleted RR is never seen as
    # "missing" and resurrected. Normalized identity guards against subject-name
    # drift ('Physics · Class 12' vs 'Physics 12') causing a phantom recreate.
    rr_idents = {_subj_ident(*_display_base_cls(s)) for (s,) in db.query(VideoTask.subject)
                 .filter(VideoTask.teacher_id == tp.id, VideoTask.kind == "rapid_revision")
                 .distinct().all() if (s or "").strip()}
    missing = [s for s in os_subjects
               if _subj_ident(*_display_base_cls(s)) not in rr_idents]
    if not missing:
        return False
    _u = db.query(User).filter(User.id == tp.user_id).first()
    _inactive = bool(_u is not None and _u.is_active is False)
    for subj in missing:
        rt = VideoTask(teacher_id=tp.id,
                       title="Rapid Revision — %s (All Chapters)" % subj,
                       kind="rapid_revision", subject=subj,
                       video_type="Rapid Revision",
                       status="assigned", proposed_by="admin", proposal_ok="approved",
                       deadline=_dl(RAPID_REVISION_DEADLINE))
        db.add(rt)
        db.flush()
        _hist_add(rt, "assigned", "Rapid Revision task auto-created — %s (One Shot parity)" % subj)
        if tp.user_id and not _inactive:
            _vt_notify(db, tp.user_id, "Rapid Revision Task — %s" % subj,
                       'A Rapid Revision task for %s is now in My Tasks — record a rapid '
                       'revision video of every chapter and paste each chapter\'s link in '
                       'front of it. Deadline: %s.'
                       % (subj, _dl(RAPID_REVISION_DEADLINE).strftime("%d %b %Y")),
                       _defer=_defer)
    return True


def _cancelled_idents(db, tid, kind):
    """Normalized subject identities that have a SOFT-DELETED (cancelled) special task
    of this kind — used to make deletion stick: the self-heal must never resurrect them."""
    out = set()
    for (s,) in (db.query(VideoTask.subject)
                 .filter(VideoTask.teacher_id == tid, VideoTask.kind == kind,
                         VideoTask.cancelled.is_(True)).distinct().all()):
        if (s or "").strip():
            out.add(_subj_ident(*_display_base_cls(s)))
    return out


def _is_nios_teacher(db, tp):
    """True agar teacher NIOS workspace ka hai (default). Non-NIOS (BOSSE / college)
    teachers ko auto One Shot / Rapid Revision NAHI milte — unke video tasks admin
    manually assign karta hai."""
    try:
        from category_models import Category as _Cat, TeacherCategory as _TC
        nios = db.query(_Cat).filter(_Cat.internal_key == "nios").first()
        if not nios:
            return True   # category system set nahi -> purana NIOS behavior
        has_nios = db.query(_TC).filter(
            _TC.teacher_id == tp.id, _TC.category_id == nios.id,
            _TC.status == "active").first() is not None
        if has_nios:
            return True
        other = db.query(_TC).filter(
            _TC.teacher_id == tp.id, _TC.status == "active").first()
        if other:
            return False   # NIOS nahi, kisi aur (BOSSE/college) category me -> non-NIOS
        return True        # koi category assignment hi nahi -> default NIOS
    except Exception:
        return True


def _cancel_auto_special(db, tp):
    """Non-NIOS teacher ke pehle se auto-bane One Shot / Rapid Revision tasks hata do
    (soft cancel) — portal se gayab ho jayein."""
    changed = False
    try:
        for t in db.query(VideoTask).filter(
                VideoTask.teacher_id == tp.id,
                VideoTask.kind.in_(["one_shot", "rapid_revision"]),
                VideoTask.cancelled.isnot(True)).all():
            t.cancelled = True
            changed = True
        if changed:
            db.commit()
    except Exception:
        db.rollback()


def _ensure_special_teacher(db, tp):
    """Teacher ke One Shot (per subject) + Rapid Revision tasks banao/sync karo.
    Idempotent + self-heal: purane naam formats rename, duplicate tasks merge,
    links/history kabhi delete nahi hote."""
    # Non-NIOS (BOSSE / college) teacher -> auto One Shot/Rapid Revision band + purane cancel
    if not _is_nios_teacher(db, tp):
        _cancel_auto_special(db, tp)
        return
    # Auto-create notifications ka phone-push commit SUCCESS ke baad hi bhejo (warna commit
    # rollback hone par bhi push jaata tha -> same notification phone par baar-baar spam).
    _pending = []   # [(user_id, title, message, link), ...]
    def _flush_pending(ok):
        if ok:
            for _j in _pending:
                try: _vt_push(db, *_j)
                except Exception: pass
        _pending.clear()
    changed = _ensure_kind_parity(db, tp, _defer=_pending)
    subs = _teacher_subject_list(db, tp)
    if not subs:
        # v115: subjects empty ho tab bhi duplicate-merge chalao — warna pehle bane
        # duplicate special tasks (subject baad me hatne par) kabhi heal nahi hote.
        try:
            if _dedupe_special(db, tp.id, "one_shot"):
                changed = True
            if _dedupe_special(db, tp.id, "rapid_revision"):
                changed = True
        except Exception:
            db.rollback()
            changed = False
        if changed:
            try:
                db.commit()
                _flush_pending(True)
            except Exception:
                db.rollback()
                _flush_pending(False)
        else:
            _flush_pending(False)
        return
    _u = db.query(User).filter(User.id == tp.user_id).first()
    # Inactive teacher ke tasks bhi sync/create hote rahenge (admin monitor me
    # One Shot vs Rapid Revision parity ke liye) — bas notification nahi jayega.
    _inactive = bool(_u is not None and _u.is_active is False)
    named = _special_subject_names(db, tp, subs)   # [(raw_name, cls, stable_display)]
    _cx_os = _cancelled_idents(db, tp.id, "one_shot")        # deliberately-deleted One Shots
    _cx_rr = _cancelled_idents(db, tp.id, "rapid_revision")  # deliberately-deleted Rapid Revisions
    # One Shot — har subject ka ek task, chapters syllabus/timetable se
    for nm, cl, display in named:
        titles, _src = _chapters_for(db, tp.id, nm, cl)
        t = (db.query(VideoTask)
             .filter(VideoTask.teacher_id == tp.id, VideoTask.kind == "one_shot",
                     VideoTask.subject == display)
             .order_by(VideoTask.id.asc()).first())
        # purane naam ('Physics' / 'Physics · Class 12') ke tasks HAMESHA rename —
        # canonical task pehle se ho tab bhi, warna legacy kabhi heal nahi hoga
        legacy = _legacy_subject_names(nm, cl, display)
        if legacy:
            q = (db.query(VideoTask)
                 .filter(VideoTask.teacher_id == tp.id, VideoTask.kind == "one_shot",
                         VideoTask.subject.in_(legacy))
                 .order_by(VideoTask.id.asc()))
            if t:
                q = q.filter(VideoTask.id != t.id)
            for lt in q.all():
                lt.subject = display
                lt.title = "One Shot — %s (All Chapters)" % display
                _hist_add(lt, "edited", "Subject name standardized: %s" % display)
                changed = True
                if t is None:
                    t = lt
        # SPAM-FIX: exact subject-string match na mile to normalized identity se
        # EXISTING active task dhoondho aur reuse karo — warna har poll ek naya task
        # ban-ke-merge hota tha aur same "is now in My Tasks" push baar-baar jaata tha.
        if t is None:
            t = _find_special_by_ident(db, tp.id, "one_shot",
                                       _subj_ident(*_display_base_cls(display)))
            if t is not None and (t.subject or "") != display:
                t.subject = display
                t.title = "One Shot — %s (All Chapters)" % display
                _hist_add(t, "edited", "Subject name standardized: %s" % display)
                changed = True
        # Respect a deliberate delete: a cancelled One Shot for this subject (exact match
        # or under a name variant) must be neither re-synced nor resurrected.
        if (t is not None and getattr(t, "cancelled", False)) or \
           (t is None and _subj_ident(*_display_base_cls(display)) in _cx_os):
            continue
        if not t:
            t = VideoTask(teacher_id=tp.id, title="One Shot — %s (All Chapters)" % display,
                          kind="one_shot", subject=display, video_type="One Shot Video",
                          status="assigned", proposed_by="admin", proposal_ok="approved",
                          deadline=_dl(ONE_SHOT_DEADLINE))
            db.add(t)
            db.flush()
            _hist_add(t, "assigned", "One Shot task auto-created — %s" % display)
            if tp.user_id and not _inactive:
                _vt_notify(db, tp.user_id, "One Shot Task — %s" % display,
                           'A One Shot video task for %s is now in My Tasks — record one-shot '
                           'videos of every chapter and paste each chapter\'s link in front of it. '
                           'Deadline: %s.' % (display, _dl(ONE_SHOT_DEADLINE).strftime("%d %b %Y")),
                           _defer=_pending)
            changed = True
        # deadline ko current constant pe sync rakho (bina notify) — purane tasks bhi
        # nayi deadline (31 Dec) dikhayein, chahe wo pehle Sep deadline se bane ho.
        try:
            _want_os_dl = _dl(ONE_SHOT_DEADLINE)
            if t is not None and t.deadline != _want_os_dl:
                t.deadline = _want_os_dl
                changed = True
        except Exception:
            pass
        _psr = _pe_sync_prune(db, t, tp.id, nm, cl)
        if _psr is None:
            if titles and _sync_chapters(db, t, titles):
                changed = True
        elif _psr:
            changed = True
    # Rapid Revision — har subject ka ek task, chapters syllabus/timetable se (One Shot jaisa)
    for nm, cl, display in named:
        titles, _src = _chapters_for(db, tp.id, nm, cl)
        rt = (db.query(VideoTask)
              .filter(VideoTask.teacher_id == tp.id, VideoTask.kind == "rapid_revision",
                      VideoTask.subject == display)
              .order_by(VideoTask.id.asc()).first())
        legacy = _legacy_subject_names(nm, cl, display)
        if legacy:
            q = (db.query(VideoTask)
                 .filter(VideoTask.teacher_id == tp.id, VideoTask.kind == "rapid_revision",
                         VideoTask.subject.in_(legacy))
                 .order_by(VideoTask.id.asc()))
            if rt:
                q = q.filter(VideoTask.id != rt.id)
            for lt in q.all():
                lt.subject = display
                lt.title = "Rapid Revision — %s (All Chapters)" % display
                _hist_add(lt, "edited", "Subject name standardized: %s" % display)
                changed = True
                if rt is None:
                    rt = lt
        # SPAM-FIX: identity se existing active Rapid Revision reuse (One Shot jaisa) —
        # exact-string drift pe dobara create/notify kabhi nahi.
        if rt is None:
            rt = _find_special_by_ident(db, tp.id, "rapid_revision",
                                        _subj_ident(*_display_base_cls(display)))
            if rt is not None and (rt.subject or "") != display:
                rt.subject = display
                rt.title = "Rapid Revision — %s (All Chapters)" % display
                _hist_add(rt, "edited", "Subject name standardized: %s" % display)
                changed = True
        # Respect a deliberate delete (same as One Shot above).
        if (rt is not None and getattr(rt, "cancelled", False)) or \
           (rt is None and _subj_ident(*_display_base_cls(display)) in _cx_rr):
            continue
        if not rt:
            rt = VideoTask(teacher_id=tp.id,
                           title="Rapid Revision — %s (All Chapters)" % display,
                           kind="rapid_revision", subject=display,
                           video_type="Rapid Revision",
                           status="assigned", proposed_by="admin", proposal_ok="approved",
                           deadline=_dl(RAPID_REVISION_DEADLINE))
            db.add(rt)
            db.flush()
            _hist_add(rt, "assigned", "Rapid Revision task auto-created — %s" % display)
            if tp.user_id and not _inactive:
                _vt_notify(db, tp.user_id, "Rapid Revision Task — %s" % display,
                           'A Rapid Revision task for %s is now in My Tasks — record a rapid '
                           'revision video of every chapter and paste each chapter\'s link in '
                           'front of it. Deadline: %s.'
                           % (display, _dl(RAPID_REVISION_DEADLINE).strftime("%d %b %Y")),
                           _defer=_pending)
            changed = True
        try:
            _want_rr_dl = _dl(RAPID_REVISION_DEADLINE)
            if rt is not None and rt.deadline != _want_rr_dl:
                rt.deadline = _want_rr_dl
                changed = True
        except Exception:
            pass
        _psr = _pe_sync_prune(db, rt, tp.id, nm, cl)
        if _psr is None:
            if titles and _sync_chapters(db, rt, titles):
                changed = True
        elif _psr:
            changed = True
    # v92: syllabus-connected custom PROJECTS bhi PE-only (One Shot/RR jaisa) —
    # item_source 'custom' wale projects ke items admin ke banaye hue hain, unhe chhedo nahi.
    for pt in (db.query(VideoTask)
               .filter(VideoTask.teacher_id == tp.id, VideoTask.kind == "project",
                       VideoTask.item_source == "syllabus",
                       VideoTask.cancelled.isnot(True)).all()):
        base, pcls = _display_base_cls(pt.subject)
        if base and _pe_sync_prune(db, pt, tp.id, base, pcls):
            changed = True
    # Legacy single-task format (subject="" — ek task jisme har subject ki ek row thi)
    # migrate: purane links naye per-subject task ki history me note karke task delete.
    # v79: purane format me subject "" ke saath-saath "All Subjects" bhi aata
    # tha (case/space koi bhi) — dono pakdo, warna legacy card kabhi delete
    # nahi hota aur saare subjects ek hi card me dikhte rehte hain.
    legacy_single = [t for t in (db.query(VideoTask)
                     .filter(VideoTask.teacher_id == tp.id,
                             VideoTask.kind == "rapid_revision")
                     .all())
                     if (t.subject or "").strip().lower() in ("", "all subjects")]
    if legacy_single:
        legacy_map = {}
        for nm, cl, display in named:
            legacy_map[display.lower()] = display
            for lg in _legacy_subject_names(nm, cl, display):
                legacy_map[lg.lower()] = display
        for old in legacy_single:
            rows = (db.query(VideoTaskChapter)
                    .filter(VideoTaskChapter.task_id == old.id).all())
            for crow in rows:
                tgt_disp = legacy_map.get((crow.title or "").strip().lower())
                if not tgt_disp or not (crow.link or "").strip():
                    continue
                nrt = (db.query(VideoTask)
                       .filter(VideoTask.teacher_id == tp.id,
                               VideoTask.kind == "rapid_revision",
                               VideoTask.subject == tgt_disp)
                       .order_by(VideoTask.id.asc()).first())
                if nrt is not None:
                    _hist_add(nrt, "progress",
                              'Migrated subject-level link for %s: %s' % (tgt_disp, crow.link))
            for crow in rows:
                db.delete(crow)
            db.delete(old)
            changed = True
    # task-level duplicate merge (rename ke baad bhi ban sakte hain)
    if _dedupe_special(db, tp.id, "one_shot"):
        changed = True
    if _dedupe_special(db, tp.id, "rapid_revision"):
        changed = True
    if changed:
        try:
            db.commit()
            _flush_pending(True)    # push ab bhejo — task pakka save ho gaya
        except Exception:
            db.rollback()
            _flush_pending(False)   # commit fail -> koi push nahi (spam ka ilaaj)
    else:
        _flush_pending(False)

# ~2MB image ka base64 — isse bada payload proxy/DB dono ke liye risky.
# Frontend compress karta hai; ye server-side safety net hai.
MAX_B64 = 2_800_000


def _checked_b64(payload):
    b64 = payload.get("thumbnail_b64") or None
    if b64 and len(b64) > MAX_B64:
        raise HTTPException(400, "Thumbnail image is too large. Please paste a drive "
                                 "link instead, or choose a smaller image.")
    if b64:
        # seedha R2 par bhej do (base64 store na ho) — fail ho to base64 hi rahe
        try:
            return __import__("r2_storage").normalize(b64, "thumbnails", "image/jpeg")
        except Exception:
            return b64
    return b64


def _vt_push(db, user_id, title, message, link=None):
    """SIRF phone push (non-transactional queue). Ise DB commit ke BAAD call karo —
    warna commit rollback ho jaane par bhi push nikal jaata tha, aur same auto
    One Shot/Rapid Revision notification phone par baar-baar (har poll/minute) aata
    tha. Ye us spam ka root-cause fix hai."""
    if not user_id:
        return
    try:  # phone push bhi (editor/graphics/youtuber/teacher pipeline chat)
        import push_service, re as _re
        _t = _re.sub(r"^[\s\W_]*(?=[A-Za-z0-9ऀ-ॿ])", "", str(title or "")).strip() or "MVS Foundation"
        _pp = push_service.portal_for_user(db, user_id)   # recipient ka portal -> SAHI app khule
        push_service.enqueue([user_id], _t, message, url=(link or (("/" + _pp) if _pp else "/")), portal=_pp)
    except Exception:
        pass


def _vt_notify(db, user_id, title, message, ntype="video_task", link=None, _defer=None):
    """Notification row add karo + phone push. _defer ek list ho to push TURANT nahi
    bhejte — job us list me daal dete hain, taaki caller COMMIT success ke baad hi
    push kare (commit rollback ho to koi push na jaaye)."""
    if not user_id:
        return
    _n = Notification(user_id=user_id, title=title, message=message,
                      notif_type=ntype, link=link or None)
    _n._mvs_pushed = True   # _vt_push khud (commit ke baad) push karta hai -> auto-push listener skip
    db.add(_n)
    if _defer is not None:
        _defer.append((user_id, title, message, link))
        return
    _vt_push(db, user_id, title, message, link)


def _vtc_ref_snapshot(db, ref_ids):
    """Bulk: {task_id: {id,title,status,channel}} for the tasks referenced by chat messages.
    Ek hi query me saare referenced tasks ka chhota snapshot (chip render karne ke liye)."""
    out = {}
    ids = [int(x) for x in set(ref_ids) if x]
    if not ids:
        return out
    try:
        for t in db.query(VideoTask).filter(VideoTask.id.in_(ids)).all():
            out[t.id] = {"id": t.id, "title": (t.title or ""),
                         "status": (t.status or ""),
                         "channel": (t.channel_name or "")}
    except Exception:
        pass
    return out


def _vtc_out(db, c, ref_cache=None):
    _at = ""
    if c.created_at:
        try:
            from datetime import timezone as _tz, timedelta as _td
            _y = c.created_at.replace(tzinfo=_tz.utc).astimezone(_tz(_td(hours=5, minutes=30)))
            _at = _y.strftime("%d %b %Y, %I:%M %p")
        except Exception:
            _at = c.created_at.strftime("%d %b %Y, %I:%M %p")
    o = {"id": c.id, "task_id": c.task_id, "user_id": c.user_id,
         "author": c.author_name or "", "role": c.author_role or "",
         "message": c.message or "",
         "attachment_url": getattr(c, "attachment_url", "") or "",
         "audience": getattr(c, "audience", "creator") or "creator",
         "at": _at}
    _rid = getattr(c, "ref_task_id", None)
    if _rid:
        o["ref_task_id"] = _rid
        snap = None
        if ref_cache is not None:
            snap = ref_cache.get(_rid)
        elif db is not None:
            snap = _vtc_ref_snapshot(db, [_rid]).get(_rid)
        if snap:
            o["ref_task"] = snap
    return o


def _vtc_list(db, task_id, audience=None):
    q = (db.query(VideoTaskComment)
         .filter(VideoTaskComment.task_id == task_id))
    if audience == "creator":
        # Teacher-facing: only creator messages (NULL/'' from old rows = creator too).
        q = q.filter(or_(VideoTaskComment.audience == None,
                         VideoTaskComment.audience == "",
                         VideoTaskComment.audience == "creator"))
    elif audience == "internal":
        q = q.filter(VideoTaskComment.audience == "internal")
    elif audience == "editor":
        # YouTuber <-> editor channel
        q = q.filter(VideoTaskComment.audience == "editor")
    elif audience:
        # any other explicit thread (direct pairs: te_ed / te_gf / ed_gf, project, etc.)
        q = q.filter(VideoTaskComment.audience == audience)
    rows = q.order_by(VideoTaskComment.id.asc()).all()
    ref_cache = _vtc_ref_snapshot(db, [getattr(r, "ref_task_id", None) for r in rows])
    return [_vtc_out(db, c, ref_cache) for c in rows]


def _vtc_list_v(db, task_id, audience=None, viewer_id=None):
    """Like _vtc_list but adds read-receipt info from the viewer's perspective:
    mine=True for the viewer's own messages, seen=True if the OTHER side has read them."""
    items = _vtc_list(db, task_id, audience)
    if not viewer_id:
        return items
    try:
        from models import VideoTaskChatRead
        aud = audience or "creator"
        others_max = 0
        for r in (db.query(VideoTaskChatRead)
                  .filter(VideoTaskChatRead.task_id == task_id,
                          VideoTaskChatRead.audience == aud).all()):
            if r.user_id and r.user_id != viewer_id:
                others_max = max(others_max, r.last_read_id or 0)
        for o in items:
            o["mine"] = (o.get("user_id") == viewer_id)
            o["seen"] = bool(o.get("user_id") == viewer_id and o.get("id", 0) <= others_max)
    except Exception:
        pass
    return items


def _vtc_add(db, task_id, user, message, role, attachment_url="", audience="creator", ref_task_id=None):
    msg = (message or "").strip()
    att = (attachment_url or "").strip()
    if not msg and not att:
        return None
    c = VideoTaskComment(task_id=task_id, user_id=getattr(user, "id", None),
                         author_name=getattr(user, "name", "") or "",
                         author_role=role, message=msg)
    try:
        c.attachment_url = att
        c.audience = audience or "creator"
    except Exception:
        pass
    # optional: kis task ke baare me ye message hai (WhatsApp-style attach)
    try:
        _rid = int(ref_task_id) if ref_task_id not in (None, "", 0, "0") else None
        if _rid:
            c.ref_task_id = _rid
    except Exception:
        pass
    db.add(c); db.flush()
    return c


def _review_chat_add(db, user, task_id, message, images, role, attachment_url=""):
    """Add message(s) to a task's teacher<->editor REVIEW thread (audience='review').
    Supports MULTIPLE pasted screenshots: the text rides on the first image (or alone),
    each extra image becomes its own image-only bubble so the whole thread renders cleanly.
    Returns the list of created comment dicts (via _vtc_out)."""
    import production_core as _pc
    t = db.query(VideoTask).filter(VideoTask.id == int(task_id)).first()
    if not t:
        raise HTTPException(404, "Task not found")
    urls = []
    _direct = (attachment_url or "").strip()
    if _direct:
        urls = [_direct]
    elif images:
        try:
            urls = _pc.save_images(db, t, list(images)[:8], "review", None, user, return_urls=True) or []
        except Exception:
            urls = []
    msg = (message or "").strip()
    out = []
    if not msg and not urls:
        return out
    if not urls:
        c = _vtc_add(db, task_id, user, msg, role, "", "review")
        if c:
            out.append(_vtc_out(db, c))
    else:
        for i, u in enumerate(urls):
            c = _vtc_add(db, task_id, user, (msg if i == 0 else ""), role, u, "review")
            if c:
                out.append(_vtc_out(db, c))
    return out


def _chat_party_tasks(db, task_id, audience=None):
    """Is chat ke counterpart (jis worker se baat ho rahi hai) ki active tasks —
    composer ke 'attach task' dropdown ke liye. audience se worker decide hota hai:
      creator/te_ed/te_gf -> teacher (task.teacher_id)
      editor/ed_gf        -> editor  (task.editor_id)
      internal            -> graphics designer (GraphicsTask.graphics_id)
    Har entry: {id,title,status,channel}. Current task hamesha list me."""
    out = []
    try:
        t = db.query(VideoTask).filter(VideoTask.id == task_id).first()
        if not t:
            return out
        aud = (audience or "creator").strip().lower()
        DONE = ("uploaded", "completed")
        # Video done/finalized (QC approved / ready for youtube / uploaded / completed) -> ab
        # active nahi, attach-list me na dikhe. Lifecycle production ka sahi source hai.
        DONE_LC = ("ready_for_youtube", "qc_approved", "uploaded", "completed")
        rows = []
        if aud in ("editor", "ed_gf"):
            eid = getattr(t, "editor_id", None)
            if eid:
                rows = (db.query(VideoTask)
                        .filter(VideoTask.editor_id == eid)
                        .order_by(VideoTask.id.desc()).limit(60).all())
        elif aud == "internal":
            try:
                from models import GraphicsTask
                g = db.query(GraphicsTask).filter(GraphicsTask.task_id == task_id).first()
                gid = getattr(g, "graphics_id", None) if g else None
                if gid:
                    rows = (db.query(VideoTask)
                            .join(GraphicsTask, GraphicsTask.task_id == VideoTask.id)
                            .filter(GraphicsTask.graphics_id == gid)
                            .order_by(VideoTask.id.desc()).limit(60).all())
            except Exception:
                rows = []
        else:
            tid_owner = getattr(t, "teacher_id", None)
            if tid_owner:
                rows = (db.query(VideoTask)
                        .filter(VideoTask.teacher_id == tid_owner)
                        .order_by(VideoTask.id.desc()).limit(60).all())
        seen = set()
        # current task pehle
        for tk in ([t] + list(rows)):
            if not tk or tk.id in seen:
                continue
            seen.add(tk.id)
            st = (tk.status or "")
            lc = (getattr(tk, "lifecycle", "") or "")
            # done/finalized tasks skip (current task chhod ke) — status YA lifecycle se
            if tk.id != t.id and (st in DONE or lc in DONE_LC):
                continue
            out.append({"id": tk.id, "title": (tk.title or ""),
                        "status": st, "lifecycle": lc, "channel": (tk.channel_name or ""),
                        "current": (tk.id == t.id)})
            if len(out) >= 40:
                break
    except Exception:
        pass
    return out


def _vtc_aud_filter(q, audience):
    aud = audience or "creator"
    if aud == "creator":
        return q.filter(or_(VideoTaskComment.audience == None,
                            VideoTaskComment.audience == "",
                            VideoTaskComment.audience == "creator"))
    return q.filter(VideoTaskComment.audience == aud)


def _vtc_mark_read(db, user, task_id, audience):
    """Mark the given thread as read up to the latest message for this user."""
    try:
        from models import VideoTaskChatRead
        uid = getattr(user, "id", None)
        if not uid:
            return
        aud = audience or "creator"
        maxid = _vtc_aud_filter(
            db.query(func.max(VideoTaskComment.id)).filter(VideoTaskComment.task_id == task_id),
            aud).scalar() or 0
        r = db.query(VideoTaskChatRead).filter_by(user_id=uid, task_id=task_id, audience=aud).first()
        if r:
            if (r.last_read_id or 0) < maxid:
                r.last_read_id = maxid
        else:
            db.add(VideoTaskChatRead(user_id=uid, task_id=task_id, audience=aud, last_read_id=maxid))
        db.commit()
    except Exception:
        db.rollback()


def _vtc_unread_bulk(db, uid, task_ids):
    """{task_id: {teacher:N, graphics:N, editor:N}} unread counts for viewer uid (bulk, 2 queries)."""
    out = {}
    if not task_ids or not uid:
        return out
    try:
        from models import VideoTaskChatRead
        reads = {}
        for r in (db.query(VideoTaskChatRead)
                  .filter(VideoTaskChatRead.user_id == uid,
                          VideoTaskChatRead.task_id.in_(task_ids)).all()):
            reads[(r.task_id, r.audience or "creator")] = r.last_read_id or 0
        # Har audience apni ALAG category me — warna review / direct-pair / per-chapter messages
        # galti se "teacher" me gin ke "Chat with Teacher" pe unread dikha dete the.
        _catmap = {"creator": "teacher", "": "teacher", None: "teacher",
                   "internal": "graphics", "editor": "editor",
                   "review": "review", "te_ed": "te_ed", "te_gf": "te_gf", "ed_gf": "ed_gf"}
        for c in (db.query(VideoTaskComment.id, VideoTaskComment.task_id,
                           VideoTaskComment.audience, VideoTaskComment.user_id)
                  .filter(VideoTaskComment.task_id.in_(task_ids)).all()):
            aud = c.audience or "creator"
            lr = reads.get((c.task_id, aud), 0)
            if c.id > lr and c.user_id != uid:
                cat = _catmap.get(aud)
                if not cat:
                    continue   # unknown/other (e.g. per-chapter "chap<cid>...") — task unread me nahi
                d = out.setdefault(c.task_id, {})
                d[cat] = d.get(cat, 0) + 1
    except Exception:
        pass
    return out


def _chat_touch(db, user, task_id, audience, typing=None):
    """Record the user as active on this chat thread; optionally set typing."""
    try:
        from models import ChatPresence
        from datetime import datetime as _dt, timedelta as _tdp
        uid = getattr(user, "id", None)
        if not uid:
            return
        aud = audience or "creator"
        now = _dt.utcnow()
        r = db.query(ChatPresence).filter_by(user_id=uid, task_id=task_id, audience=aud).first()
        if not r:
            r = ChatPresence(user_id=uid, task_id=task_id, audience=aud)
            db.add(r)
        r.last_seen = now
        r.author_name = getattr(user, "name", "") or r.author_name or ""
        if typing is True:
            r.typing_until = now + _tdp(seconds=6)
        elif typing is False:
            r.typing_until = None
        db.commit()
        _chat_touch_global(db, user)
    except Exception:
        db.rollback()


def _chat_touch_global(db, user):
    """Global 'I'm active' marker (task_id=0) — set on any chat activity or heartbeat.
    Lets us show a user as Online whenever their portal is open, not only in an open chat."""
    try:
        from models import ChatPresence
        from datetime import datetime as _dt
        uid = getattr(user, "id", None)
        if not uid:
            return
        r = db.query(ChatPresence).filter_by(user_id=uid, task_id=0, audience="__g__").first()
        if not r:
            r = ChatPresence(user_id=uid, task_id=0, audience="__g__")
            db.add(r)
        r.last_seen = _dt.utcnow()
        r.author_name = getattr(user, "name", "") or r.author_name or ""
        db.commit()
    except Exception:
        db.rollback()


def _chat_online_uids(db, uids):
    """Subset of uids that are globally active within the last 60s."""
    out = set()
    try:
        from models import ChatPresence
        from datetime import datetime as _dt, timedelta as _tdp
        if not uids:
            return out
        now = _dt.utcnow()
        for r in (db.query(ChatPresence)
                  .filter(ChatPresence.task_id == 0, ChatPresence.audience == "__g__",
                          ChatPresence.user_id.in_(list(uids))).all()):
            if r.last_seen and (now - r.last_seen) <= _tdp(seconds=60):
                out.add(r.user_id)
    except Exception:
        pass
    return out


_PAIR_AUDS = ("te_ed", "te_gf", "ed_gf")


def _pair_members(db, task_id, audience, viewer_id=None):
    """User-ids of the TWO roles in a direct-pair thread (te_ed/te_gf/ed_gf) — no managers."""
    ids = set()
    try:
        from models import (VideoTask, TeacherProfile, ProductionStaffProfile, GraphicsTask)
        t = db.query(VideoTask).filter(VideoTask.id == task_id).first()
        if not t:
            return ids
        aud = audience or ""
        # teacher side
        if aud in ("te_ed", "te_gf"):
            try:
                from video_tasks import _collab_all_ids as _cai
                tids = _cai(t)
            except Exception:
                tids = [t.teacher_id] if getattr(t, "teacher_id", None) else []
            for tid in tids:
                tp = db.query(TeacherProfile).filter(TeacherProfile.id == tid).first()
                if tp and tp.user_id:
                    ids.add(tp.user_id)
        # editor side
        if aud in ("te_ed", "ed_gf") and t.editor_id:
            sp = db.query(ProductionStaffProfile).filter(ProductionStaffProfile.id == t.editor_id).first()
            if sp and sp.user_id:
                ids.add(sp.user_id)
        # graphics side
        if aud in ("te_gf", "ed_gf"):
            g = db.query(GraphicsTask).filter(GraphicsTask.task_id == task_id).first()
            if g and g.graphics_id:
                sp = db.query(ProductionStaffProfile).filter(ProductionStaffProfile.id == g.graphics_id).first()
                if sp and sp.user_id:
                    ids.add(sp.user_id)
    except Exception:
        pass
    if viewer_id is not None:
        ids.discard(viewer_id)
    return ids


def _chat_counterparties(db, task_id, audience, viewer_id):
    """The user_ids on the OTHER side of this thread (specialist for the audience + all managers).
    For direct-pair audiences it returns only the two pair members (managers excluded)."""
    aud0 = audience or "creator"
    if aud0 in _PAIR_AUDS:
        return _pair_members(db, task_id, aud0, viewer_id)
    ids = set()
    try:
        from models import (VideoTask, TeacherProfile, ProductionStaffProfile,
                            GraphicsTask, User)
        t = db.query(VideoTask).filter(VideoTask.id == task_id).first()
        aud = audience or "creator"
        if aud == "creator" and t:
            try:
                from video_tasks import _collab_all_ids as _cai
                tids = _cai(t)
            except Exception:
                tids = [t.creator_id] if getattr(t, "creator_id", None) else []
            for tid in tids:
                tp = db.query(TeacherProfile).filter(TeacherProfile.id == tid).first()
                if tp and tp.user_id:
                    ids.add(tp.user_id)
        elif aud == "internal" and t:
            g = db.query(GraphicsTask).filter(GraphicsTask.task_id == task_id).first()
            if g and g.graphics_id:
                sp = db.query(ProductionStaffProfile).filter(ProductionStaffProfile.id == g.graphics_id).first()
                if sp and sp.user_id:
                    ids.add(sp.user_id)
        elif aud == "editor" and t and t.editor_id:
            sp = db.query(ProductionStaffProfile).filter(ProductionStaffProfile.id == t.editor_id).first()
            if sp and sp.user_id:
                ids.add(sp.user_id)
        # managers (PMs + admins) are always a counterparty for the specialist/teacher side
        from models import UserRole as _UR
        for u in db.query(User).filter(User.role.in_([_UR.production_manager, _UR.admin]),
                                       User.is_active == True).all():
            ids.add(u.id)
    except Exception:
        pass
    ids.discard(viewer_id)
    return ids


# which pair-audiences each role is allowed to open
# Policy: Teacher <-> Editor, aur Editor <-> Graphics direct chat allowed. Teacher <-> Graphics
# band (teacher sirf PM + Editor se). Graphics teacher se nahi, par PM + Editor se baat karega.
# Manager/Admin oversight ke liye sab dekh sakte hain.
_PAIR_ROLE_AUDS = {"teacher": {"te_ed"}, "editor": {"te_ed", "ed_gf"},
                   "graphics": {"ed_gf"}, "manager": set(_PAIR_AUDS),
                   "admin": set(_PAIR_AUDS)}


def _pair_check(role, audience):
    return audience in _PAIR_ROLE_AUDS.get(role, set())


def _resolve_chat_att(db, t, payload, user):
    """Resolve a chat attachment: pre-hosted attachment_url, else save base64 image(s) to R2."""
    _att = (payload.get("attachment_url") or "").strip()
    if not _att:
        _imgs = payload.get("images") or ([payload.get("attachment")] if payload.get("attachment") else [])
        if _imgs:
            try:
                import production_core as pc
                urls = pc.save_images(db, t, _imgs[:1], "chat", None, user, return_urls=True) or []
                if urls:
                    _att = urls[0]
            except Exception:
                _att = ""
    return _att


def _pair_notify(db, task_id, audience, sender, message):
    try:
        nm = getattr(sender, "name", "") or "Someone"
        for oid in _pair_members(db, task_id, audience, getattr(sender, "id", None)):
            _vt_notify(db, oid, "New message from " + nm,
                       (message or "\U0001F4F7 Photo")[:90], "pair_chat", str(task_id))
    except Exception:
        pass


def _chat_other_presence(db, viewer_id, task_id, audience):
    """Presence of the OTHER participant(s) on this thread: {online, last_seen, typing, name}."""
    out = {"online": False, "last_seen": "", "typing": False, "name": ""}
    try:
        from models import ChatPresence
        from datetime import datetime as _dt, timedelta as _tdp, timezone as _tz
        aud = audience or "creator"
        now = _dt.utcnow()
        rows = (db.query(ChatPresence)
                .filter(ChatPresence.task_id == task_id, ChatPresence.audience == aud)
                .all())
        best = None
        for r in rows:
            if r.user_id == viewer_id or not r.last_seen:
                continue
            if best is None or (r.last_seen or now) > (best.last_seen or now):
                best = r
        if best:
            out["name"] = best.author_name or ""
            if best.typing_until and best.typing_until > now:
                out["typing"] = True
            if best.last_seen and (now - best.last_seen) <= _tdp(seconds=40):
                out["online"] = True
            elif best.last_seen:
                try:
                    _y = best.last_seen.replace(tzinfo=_tz.utc).astimezone(_tz(_tdp(hours=5, minutes=30)))
                    out["last_seen"] = _y.strftime("%d %b, %I:%M %p")
                except Exception:
                    out["last_seen"] = best.last_seen.strftime("%d %b, %I:%M %p")
        # Portal-open = Online: if any counterparty is globally active, show Online even if they
        # haven't opened THIS chat.
        if not out["online"]:
            try:
                cps = _chat_counterparties(db, task_id, audience, viewer_id)
                if _chat_online_uids(db, cps):
                    out["online"] = True
                    out["last_seen"] = ""
            except Exception:
                pass
    except Exception:
        pass
    return out


_AUD_PARTY = {"creator": "Teacher", "internal": "Graphics", "editor": "Editor"}


def _chat_last_preview(c):
    m = (getattr(c, "message", "") or "").strip()
    if m:
        return m
    if (getattr(c, "attachment_url", "") or ""):
        return "\U0001F4F7 Photo"
    return ""


def _pm_inbox_data(db, uid, audiences, task_ids=None):
    """Grouped previews and presence. PM sees all threads. Teachers pass an exact task scope."""
    from datetime import datetime, timedelta, timezone
    from sqlalchemy import and_, case, func, or_
    from models import (VideoTask as T, VideoTaskChatRead as R, VideoTaskComment as C,
                        User, UserRole, GraphicsTask as G, TeacherProfile, ProductionStaffProfile,
                        ChatPresence as P)

    def norm(field):
        return func.coalesce(func.nullif(field, ""), "creator")

    # Legacy read markers can use "" or NULL for creator. Keep one per thread.
    recent = (db.query(func.max(R.id).label("rid")).filter(R.user_id == uid)
              .group_by(R.task_id, norm(R.audience)).subquery())
    reads = (db.query(R.task_id, norm(R.audience).label("aud"), R.last_read_id)
             .join(recent, R.id == recent.c.rid).subquery())
    aud = norm(C.audience)
    unseen = and_(C.id > func.coalesce(reads.c.last_read_id, 0),
                  or_(C.user_id != uid, C.user_id.is_(None)))
    def batches(ids):
        values = sorted(set(i for i in ids if i))
        for start in range(0, len(values), 800):
            yield values[start:start+800]

    summarized = (db.query(func.min(C.id).label("first_id"), func.max(C.id).label("last_id"),
                         func.sum(case((unseen, 1), else_=0)).label("n"))
                  .outerjoin(reads, and_(C.task_id == reads.c.task_id, aud == reads.c.aud))
                  .filter(aud.in_(sorted(audiences))).group_by(C.task_id, aud))
    last_by, unread = {}, {}
    for group in ([None] if task_ids is None else batches(task_ids)):
        threads = (summarized if group is None else summarized.filter(C.task_id.in_(group))).subquery()
        for c, n in (db.query(C, threads.c.n).join(threads, C.id == threads.c.last_id)
                     .order_by(threads.c.first_id)):
            key = (c.task_id, c.audience or "creator")
            last_by[key], unread[key] = c, int(n or 0)

    def names(model, ids):
        result = {}
        for group in batches(ids):
            for pid, user_id, name in (db.query(model.id, model.user_id, User.name)
                    .outerjoin(User, User.id == model.user_id).filter(model.id.in_(group))):
                result[pid] = (name if name is not None else "#" + str(pid), user_id)
        return result

    tasks, graphics, first_gfx, latest = {}, {}, {}, {}
    for group in batches((tid for tid, _ in last_by) if task_ids is None else task_ids):
        for t in db.query(T.id, T.title, T.channel_name, T.teacher_id, T.editor_id,
                          T.collab_teacher_ids).filter(T.id.in_(group)):
            tasks[t.id] = t
        for g in (() if task_ids is not None else db.query(G.task_id, G.graphics_id).filter(G.task_id.in_(group)).order_by(G.id)):
            graphics[g.task_id] = g
            first_gfx.setdefault(g.task_id, g.graphics_id)
        for p in (db.query(P.task_id, P.audience, P.last_seen, P.user_id)
                  .filter(P.task_id.in_(group), P.last_seen.isnot(None))):
            if p.user_id != uid:
                key = (p.task_id, p.audience)
                latest[key] = max(p.last_seen, latest.get(key, p.last_seen))
    staff = names(ProductionStaffProfile, [t.editor_id for t in tasks.values()] +
                  list(first_gfx.values()) + [g.graphics_id for g in graphics.values()])
    teachers = names(TeacherProfile, (pid for t in tasks.values() for pid in _collab_all_ids(t)))
    now = datetime.utcnow()
    active = {u for u, in db.query(P.user_id).filter(P.task_id == 0, P.audience == "__g__",
                                                     P.last_seen >= now - timedelta(seconds=60))}
    active.discard(uid)
    managers = {u for u, in db.query(User.id).filter(User.role.in_([UserRole.admin, UserRole.production_manager]),
                                                     User.is_active == True)}
    def presence(tid, audience):
        task = tasks[tid]
        seen = latest.get((tid, audience))
        online = bool(seen and now - seen <= timedelta(seconds=40))
        if not online:
            parties = set()
            if audience not in _PAIR_AUDS and not active.isdisjoint(managers):
                online = True
            if audience in ("creator", "te_ed", "te_gf"):
                parties.update(teachers[pid][1] for pid in _collab_all_ids(task) if pid in teachers)
            if audience in ("editor", "te_ed", "ed_gf") and task.editor_id in staff:
                parties.add(staff[task.editor_id][1])
            if audience in ("internal", "te_gf", "ed_gf") and first_gfx.get(tid) in staff:
                parties.add(staff[first_gfx[tid]][1])
            online = online or not active.isdisjoint(parties)
        label = ""
        if not online and seen:
            label = seen.replace(tzinfo=timezone.utc).astimezone(timezone(
                timedelta(hours=5, minutes=30))).strftime("%d %b, %I:%M %p")
        return {"online": online, "last_seen": label}

    return tasks, last_by, unread, graphics, staff, teachers, presence


def _chat_inbox(db, user, role, *, pm_summary=False, teacher_summary=False):
    """WhatsApp-style conversation list for the Chat Manager.
    role in: manager (PM/admin oversight of ALL threads), editor, graphics, teacher, youtuber.
    Returns [{task_id, audience, title, channel, party_name, party_role, party_uid,
              unread, last, last_at, last_at_ts, last_mine, online, last_seen}]."""
    from datetime import datetime as _dt, timedelta as _td, timezone as _tz
    from models import (VideoTask, GraphicsTask, TeacherProfile,
                        ProductionStaffProfile, VideoTaskChatRead, User as _U)
    uid = getattr(user, "id", None)
    out = []
    if not uid:
        return out
    try:
        # 1) candidate (task_ids, audiences) for this viewer
        task_ids = set()
        auds = set()
        if role == "manager":
            auds = {"creator", "internal", "editor", "te_ed", "te_gf", "ed_gf"}
            for (tid,) in (() if pm_summary else db.query(VideoTaskComment.task_id).distinct().all()):
                if tid:
                    task_ids.add(tid)
        elif role == "editor":
            auds = {"editor", "te_ed", "ed_gf"}   # PM + Teacher + Graphics
            sp = db.query(ProductionStaffProfile).filter(
                ProductionStaffProfile.user_id == uid,
                ProductionStaffProfile.staff_role == "editor").first()
            if sp:
                for t in db.query(VideoTask.id).filter(
                        VideoTask.cancelled.isnot(True),
                        or_(VideoTask.editor_id == sp.id,
                            VideoTask.collab_editor_ids.like("%" + str(sp.id) + "%"))).all():
                    task_ids.add(t.id)
        elif role == "graphics":
            auds = {"internal", "ed_gf"}   # PM + Editor (teacher se nahi)
            sp = db.query(ProductionStaffProfile).filter(
                ProductionStaffProfile.user_id == uid,
                ProductionStaffProfile.staff_role == "graphics").first()
            if sp:
                for g in db.query(GraphicsTask.task_id).filter(GraphicsTask.graphics_id == sp.id).all():
                    if g.task_id:
                        task_ids.add(g.task_id)
        elif role == "teacher":
            auds = {"creator", "te_ed"}   # PM + Editor (graphics se direct chat band)
            tp = db.query(TeacherProfile.id).filter(TeacherProfile.user_id == uid).first()
            if tp:
                for t in db.query(VideoTask.id,VideoTask.teacher_id,VideoTask.collab_teacher_ids).filter(
                        VideoTask.cancelled.isnot(True),
                        or_(VideoTask.teacher_id == tp.id,
                            VideoTask.collab_teacher_ids.like("%" + str(tp.id) + "%"))):
                    # A LIKE match is only a candidate. Teacher 7 is not collaborator 17.
                    if tp.id in _collab_all_ids(t):
                        task_ids.add(t.id)
        elif role == "youtuber":
            auds = {"creator", "editor"}
            from models import YouTuberProfile as _YP   # class name is YouTuberProfile (capital T/P) —
            # the old 'YoutuberProfile' raised ImportError, caught below, so the inbox was ALWAYS empty.
            yp = db.query(_YP).filter(_YP.user_id == uid).first()
            if yp:
                for t in db.query(VideoTask.id).filter(
                        VideoTask.cancelled.isnot(True),
                        VideoTask.creator_type == "youtuber",
                        VideoTask.youtuber_id == yp.id).all():
                    task_ids.add(t.id)
        fast = (pm_summary and role == "manager") or (teacher_summary and role == "teacher")
        if fast:
            if role == "teacher" and not task_ids:
                return out
            tasks, last_by, unread, gtasks, sp_map, tp_map, presence = _pm_inbox_data(
                db, uid, auds, task_ids if role == "teacher" else None)
        else:
            if not task_ids:
                return out
            task_ids = list(task_ids)

            # 2) task meta — base64 thumbnail load MAT karo (inbox ko sirf title/channel chahiye);
            # warna comment wale saare tasks ka MBs ka base64 RAM me aata tha -> inbox slow.
            from sqlalchemy.orm import defer as _defer
            tasks = {}
            for t in db.query(VideoTask).options(_defer(VideoTask.thumbnail_b64)).filter(VideoTask.id.in_(task_ids)).all():
                tasks[t.id] = t
            # 3) all comments in scope, grouped per (task, aud): last comment
            def _norm(a):
                a = a or "creator"
                return "creator" if a in ("", "creator", None) else a
            last_by = {}
            for c in (db.query(VideoTaskComment)
                      .filter(VideoTaskComment.task_id.in_(task_ids))
                      .order_by(VideoTaskComment.id.asc()).all()):
                a = _norm(c.audience)
                if a not in auds:
                    continue
                last_by[(c.task_id, a)] = c  # ascending -> ends on latest
            # NOTE: yahan early-return MAT karo agar last_by khaali ho — teacher/editor/graphics ke
            # liye neeche "seed" (assigned counterpart ka naam bina message ke) add hota hai.
            if not last_by and role in ("manager", "youtuber"):
                return out
            # 4) reads for unread
            reads = {}
            for r in (db.query(VideoTaskChatRead)
                      .filter(VideoTaskChatRead.user_id == uid,
                              VideoTaskChatRead.task_id.in_(task_ids)).all()):
                reads[(r.task_id, _norm(r.audience))] = r.last_read_id or 0
            # unread counts per (task, aud)
            unread = {}
            for c in (db.query(VideoTaskComment.id, VideoTaskComment.task_id,
                               VideoTaskComment.audience, VideoTaskComment.user_id)
                      .filter(VideoTaskComment.task_id.in_(task_ids)).all()):
                a = _norm(c.audience)
                if a not in auds:
                    continue
                if c.id > reads.get((c.task_id, a), 0) and c.user_id != uid:
                    unread[(c.task_id, a)] = unread.get((c.task_id, a), 0) + 1
            # 5) specialist name lookups (for manager view: who is on the other side)
            editor_name = {}
            teacher_name = {}
            gfx_name = {}
            # editors + graphics via ProductionStaffProfile
            sp_ids = set()
            for t in tasks.values():
                if t.editor_id:
                    sp_ids.add(t.editor_id)
            gtasks = {}
            for g in db.query(GraphicsTask).filter(GraphicsTask.task_id.in_(task_ids)).all():
                gtasks[g.task_id] = g
                if g.graphics_id:
                    sp_ids.add(g.graphics_id)
            sp_map = {}
            if sp_ids:
                for sp in db.query(ProductionStaffProfile).filter(ProductionStaffProfile.id.in_(list(sp_ids))).all():
                    u = db.query(_U).filter(_U.id == sp.user_id).first() if sp.user_id else None
                    sp_map[sp.id] = (u.name if u else ("#" + str(sp.id)), sp.user_id)
            # teachers
            tp_ids = set()
            for t in tasks.values():
                if getattr(t, "teacher_id", None):
                    tp_ids.add(t.teacher_id)
            tp_map = {}
            if tp_ids:
                for tp in db.query(TeacherProfile).filter(TeacherProfile.id.in_(list(tp_ids))).all():
                    u = db.query(_U).filter(_U.id == tp.user_id).first() if tp.user_id else None
                    tp_map[tp.id] = (u.name if u else ("#" + str(tp.id)), tp.user_id)
        def _tname(t):
            return tp_map.get(getattr(t, "teacher_id", None), (None, None))
        def _ename(t):
            return sp_map.get(getattr(t, "editor_id", None), (None, None))
        def _gname(tid):
            g = gtasks.get(tid)
            return sp_map.get(g.graphics_id, (None, None)) if g else (None, None)
        now = _dt.utcnow()
        # SEED empty conversations: viewer ko apne assigned counterparts ka naam Chat Manager me
        # message se PEHLE hi dikhe (jaise hi editor/graphics assign ho), taaki wahin se chat
        # shuru kar sake. Sirf allowed pairs + jab doosri party actually assigned ho.
        seed = {}
        if role == "teacher":
            for _tid in task_ids:
                _t = tasks.get(_tid)
                if _t and getattr(_t, "editor_id", None) and "te_ed" in auds:
                    seed[(_tid, "te_ed")] = None
        elif role == "editor":
            for _tid in task_ids:
                _t = tasks.get(_tid)
                if not _t:
                    continue
                if getattr(_t, "teacher_id", None) and "te_ed" in auds:
                    seed[(_tid, "te_ed")] = None
                _g = gtasks.get(_tid)
                if _g and getattr(_g, "graphics_id", None) and "ed_gf" in auds:
                    seed[(_tid, "ed_gf")] = None
        elif role == "graphics":
            for _tid in task_ids:
                _t = tasks.get(_tid)
                if _t and getattr(_t, "editor_id", None) and "ed_gf" in auds:
                    seed[(_tid, "ed_gf")] = None
        # merge: jahan message hai wo win kare, seeds sirf gaps bharein
        conv_all = dict(seed)
        conv_all.update(last_by)
        for (tid, a), c in conv_all.items():
            t = tasks.get(tid)
            if not t:
                continue
            # party (the label + name of the OTHER side)
            party_role = "Team"
            party_name = "Production Team"
            party_uid = None
            if a in ("te_ed", "te_gf", "ed_gf"):
                tn = _tname(t); en = _ename(t); gn = _gname(tid)
                if role == "manager":
                    _pm = {"te_ed": (tn, en), "te_gf": (tn, gn), "ed_gf": (en, gn)}
                    A, B = _pm[a]
                    party_name = (A[0] or "?") + "  ↔  " + (B[0] or "?")
                    party_role = "Direct"
                elif role == "teacher":
                    if a == "te_ed":
                        party_name, party_uid = (en[0] or "Editor", en[1]); party_role = "Editor"
                    elif a == "te_gf":
                        party_name, party_uid = (gn[0] or "Graphics", gn[1]); party_role = "Graphics"
                elif role == "editor":
                    if a == "te_ed":
                        party_name, party_uid = (tn[0] or "Teacher", tn[1]); party_role = "Teacher"
                    elif a == "ed_gf":
                        party_name, party_uid = (gn[0] or "Graphics", gn[1]); party_role = "Graphics"
                elif role == "graphics":
                    if a == "te_gf":
                        party_name, party_uid = (tn[0] or "Teacher", tn[1]); party_role = "Teacher"
                    elif a == "ed_gf":
                        party_name, party_uid = (en[0] or "Editor", en[1]); party_role = "Editor"
            elif role == "manager":
                if a == "editor" and t.editor_id in sp_map:
                    party_name, party_uid = sp_map[t.editor_id]
                    party_role = "Editor"
                elif a == "internal":
                    g = gtasks.get(tid)
                    if g and g.graphics_id in sp_map:
                        party_name, party_uid = sp_map[g.graphics_id]
                    party_role = "Graphics"
                elif a == "creator" and getattr(t, "teacher_id", None) in tp_map:
                    party_name, party_uid = tp_map[t.teacher_id]
                    party_role = "Teacher"
            pres = presence(tid, a) if fast else _chat_other_presence(db, uid, tid, a)
            _ts = 0
            _atl = ""
            if c is not None and c.created_at:
                try:
                    _ts = int(c.created_at.replace(tzinfo=_tz.utc).timestamp())
                except Exception:
                    _ts = 0
                try:
                    _y = c.created_at.replace(tzinfo=_tz.utc).astimezone(_tz(_td(hours=5, minutes=30)))
                    _atl = _y.strftime("%d %b, %I:%M %p")
                except Exception:
                    _atl = ""
            out.append({
                "task_id": tid, "audience": a,
                "title": (t.title or "Untitled"),
                "channel": (getattr(t, "channel_name", "") or ""),
                "party_name": party_name, "party_role": party_role, "party_uid": party_uid,
                "unread": unread.get((tid, a), 0),
                "last": (_chat_last_preview(c) if c is not None else "Tap to start the chat"),
                "last_at": _atl, "last_at_ts": _ts,
                "last_mine": (c.user_id == uid if c is not None else False),
                "online": bool(pres.get("online")),
                "last_seen": pres.get("last_seen", ""),
            })
        # WhatsApp-style: ek counterpart PERSON = ek hi row (chahe uske paas kitne bhi task ho).
        # Sabse recent task representative banta hai, unread add hote hain, task_count set hota hai.
        # Manager/Admin oversight per-task hi rehta hai (collapse nahi).
        if role != "manager":
            grouped = {}
            singles = []
            order = []
            for row in out:
                puid = row.get("party_uid")
                if not puid:
                    singles.append(row)
                    continue
                key = (puid, row.get("audience"))
                g = grouped.get(key)
                if g is None:
                    row = dict(row)
                    row["task_count"] = 1
                    grouped[key] = row
                    order.append(key)
                else:
                    g["task_count"] = g.get("task_count", 1) + 1
                    g["unread"] = g.get("unread", 0) + row.get("unread", 0)
                    # representative = jiski activity sabse recent
                    if row.get("last_at_ts", 0) > g.get("last_at_ts", 0):
                        for _k in ("task_id", "title", "channel", "last", "last_at",
                                   "last_at_ts", "last_mine", "online", "last_seen"):
                            g[_k] = row.get(_k)
            out = singles + [grouped[k] for k in order]
        out.sort(key=lambda x: x.get("last_at_ts", 0), reverse=True)
    except Exception:
        if pm_summary or teacher_summary:
            raise
        pass
    return out


@router.get("/teacher/chat/inbox")
def teacher_chat_inbox(db: Session = Depends(get_db), current_user=Depends(get_teacher), compact: bool = False):
    _chat_touch_global(db, current_user)
    return {"conversations": _chat_inbox(db, current_user, "teacher", teacher_summary=compact)}


@router.get("/admin/chat/inbox", dependencies=[Depends(_admin_section_guard)])
def admin_chat_inbox(db: Session = Depends(get_db), current_user=Depends(get_admin)):
    """Admin oversight inbox — every task chat thread across the org."""
    _chat_touch_global(db, current_user)
    return {"conversations": _chat_inbox(db, current_user, "manager")}


@router.get("/teacher/video-tasks/{task_id}/comments")
def vt_teacher_comments(task_id: int, db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    # Teacher ko sirf creator-facing baat dikhe — PM<->graphics/editor ki internal chat nahi.
    _vtc_mark_read(db, current_user, task_id, "creator")
    _chat_touch(db, current_user, task_id, "creator")
    return {"comments": _vtc_list_v(db, task_id, "creator", getattr(current_user, "id", None)),
            "presence": _chat_other_presence(db, getattr(current_user, "id", None), task_id, "creator")}


@router.get("/teacher/video-tasks/{task_id}/party-tasks")
def vt_teacher_party_tasks(task_id: int, audience: str = "creator", db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    return {"tasks": _chat_party_tasks(db, task_id, (audience or "creator"))}


@router.post("/teacher/heartbeat")
def teacher_heartbeat(db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    _chat_touch_global(db, current_user)
    return {"ok": True}


@router.post("/teacher/video-tasks/{task_id}/chat-ping")
def vt_teacher_chat_ping(task_id: int, payload: dict = Body(default={}), db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    _chat_touch(db, current_user, task_id, "creator", typing=bool((payload or {}).get("typing")))
    return {"presence": _chat_other_presence(db, getattr(current_user, "id", None), task_id, "creator")}


@router.post("/teacher/video-tasks/{task_id}/comments")
def vt_teacher_comment_add(task_id: int, payload: dict = Body(...),
                           db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    t = db.query(VideoTask).filter(VideoTask.id == task_id).first()
    if not t:
        raise HTTPException(404, "Task not found")
    _att = (payload.get("attachment_url") or "").strip()
    if not _att:
        _imgs = payload.get("images") or ([payload.get("attachment")] if payload.get("attachment") else [])
        if _imgs:
            try:
                import production_core as pc
                urls = pc.save_images(db, t, _imgs[:1], "chat", None, current_user, return_urls=True) or []
                if urls:
                    _att = urls[0]
            except Exception:
                _att = ""
    c = _vtc_add(db, task_id, current_user, payload.get("message"), "teacher",
                 attachment_url=_att, audience="creator", ref_task_id=payload.get("ref_task_id"))
    try: _chat_touch(db, current_user, task_id, "creator", typing=False)
    except Exception: pass
    if not c:
        raise HTTPException(400, "Message cannot be empty")
    # notify managers + admins so the reply shows on their side
    try:
        import production_core as pc
        pc.notify_pms(db, "Teacher replied on a video",
                      f'{current_user.name} on "{t.title}": {(c.message or "")[:110]}',
                      "creator_chat", link=str(task_id))
    except Exception:
        pass
    for adm in db.query(User).filter(User.role == "admin", User.is_active == True).all():
        _vt_notify(db, adm.id, "Teacher replied on a video task",
                   f'{current_user.name} replied on "{t.title}": {c.message[:120]}',
                   "video_task", link=str(task_id))
    db.commit()
    return {"ok": True, "comment": _vtc_out(db, c)}


# ---- Teacher DIRECT-PAIR chats: teacher<->editor (te_ed), teacher<->graphics (te_gf) ----
@router.get("/teacher/video-tasks/{task_id}/pair-comments")
def vt_teacher_pair_get(task_id: int, audience: str = "", db: Session = Depends(get_db),
                        current_user=Depends(get_teacher)):
    aud = (audience or "").strip().lower()
    if not _pair_check("teacher", aud):
        raise HTTPException(400, "Invalid conversation")
    _vtc_mark_read(db, current_user, task_id, aud)
    _chat_touch(db, current_user, task_id, aud)
    return {"comments": _vtc_list_v(db, task_id, aud, getattr(current_user, "id", None)),
            "presence": _chat_other_presence(db, getattr(current_user, "id", None), task_id, aud)}


@router.post("/teacher/video-tasks/{task_id}/pair-comments")
def vt_teacher_pair_add(task_id: int, payload: dict = Body(...), db: Session = Depends(get_db),
                        current_user=Depends(get_teacher)):
    aud = (payload.get("audience") or "").strip().lower()
    if not _pair_check("teacher", aud):
        raise HTTPException(400, "Invalid conversation")
    t = db.query(VideoTask).filter(VideoTask.id == task_id).first()
    if not t:
        raise HTTPException(404, "Task not found")
    _att = _resolve_chat_att(db, t, payload, current_user)
    c = _vtc_add(db, task_id, current_user, payload.get("message"), "teacher",
                 attachment_url=_att, audience=aud, ref_task_id=payload.get("ref_task_id"))
    if not c:
        raise HTTPException(400, "Message cannot be empty")
    try: _chat_touch(db, current_user, task_id, aud, typing=False)
    except Exception: pass
    _pair_notify(db, task_id, aud, current_user, c.message)
    db.commit()
    return {"ok": True, "comment": _vtc_out(db, c)}


@router.post("/teacher/video-tasks/{task_id}/pair-ping")
def vt_teacher_pair_ping(task_id: int, audience: str = "", payload: dict = Body(default={}),
                         db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    aud = (audience or (payload or {}).get("audience") or "").strip().lower()
    if _pair_check("teacher", aud):
        _chat_touch(db, current_user, task_id, aud, typing=bool((payload or {}).get("typing")))
    return {"presence": _chat_other_presence(db, getattr(current_user, "id", None), task_id, aud)}


# ============================================================ PROJECT CHAT (Phase 5)
# One shared thread per project (audience='project') — teacher, PM, admin, assigned
# editors and graphics all talk together. Reuses VideoTaskComment on the project's task id.
PROJECT_KINDS = ("one_shot", "rapid_revision", "project")


def _project_or_404(db, pid):
    t = db.query(VideoTask).filter(VideoTask.id == int(pid or 0)).first()
    if not t or (getattr(t, "kind", "") or "") not in PROJECT_KINDS:
        raise HTTPException(404, "Project not found")
    return t


def _project_chat_user_ids(db, project):
    """Every user who can see a project's chat: teacher (+collab), all admins & PMs,
    assigned editors/graphics (per chapter + whole-project editor)."""
    ids = set()
    try:
        tp = _teacher_profile(db, project.teacher_id)
        if tp and tp.user_id:
            ids.add(tp.user_id)
        for cid in (_collab_extra_ids(project) or []):
            ctp = db.query(TeacherProfile).filter(TeacherProfile.id == cid).first()
            if ctp and ctp.user_id:
                ids.add(ctp.user_id)
    except Exception:
        pass
    try:
        for u in db.query(User).filter(User.role.in_(["admin", "production_manager"]),
                                       User.is_active == True).all():
            ids.add(u.id)
    except Exception:
        pass
    try:
        from models import ProductionStaffProfile as _SP
        sids = set()
        for c in db.query(VideoTaskChapter).filter(VideoTaskChapter.task_id == project.id).all():
            if getattr(c, "editor_id", None):
                sids.add(c.editor_id)
            if getattr(c, "graphics_id", None):
                sids.add(c.graphics_id)
        if getattr(project, "project_editor_id", None):
            sids.add(project.project_editor_id)
        if sids:
            for s in db.query(_SP).filter(_SP.id.in_(list(sids))).all():
                if s.user_id:
                    ids.add(s.user_id)
    except Exception:
        pass
    return ids


def _notify_project_chat(db, project, author_id, author_name, message):
    label = project.title or project.subject or "project"
    body = "%s: %s" % (author_name or "Someone", (message or "")[:120])
    for uid in _project_chat_user_ids(db, project):
        if uid and uid != author_id:
            try:
                _vt_notify(db, uid, "Project chat — %s" % label, body, link=str(project.id))
            except Exception:
                pass


def _chapter_chat_user_ids(db, project, chapter):
    """Recipients for a CHAPTER message: teacher(+collab), all admins & PMs, this chapter's
    assigned editor + graphics, and the whole-project editor. (Chapter-scoped — isse doosri
    chapter ke log unnecessarily notify nahi hote, aur isolation bana rehta hai.)"""
    ids = set()
    try:
        tp = _teacher_profile(db, project.teacher_id)
        if tp and tp.user_id:
            ids.add(tp.user_id)
        for cid2 in (_collab_extra_ids(project) or []):
            ctp = db.query(TeacherProfile).filter(TeacherProfile.id == cid2).first()
            if ctp and ctp.user_id:
                ids.add(ctp.user_id)
    except Exception:
        pass
    try:
        for u in db.query(User).filter(User.role.in_(["admin", "production_manager"]),
                                       User.is_active == True).all():
            ids.add(u.id)
    except Exception:
        pass
    try:
        from models import ProductionStaffProfile as _SP
        sids = set()
        if getattr(chapter, "editor_id", None):
            sids.add(chapter.editor_id)
        if getattr(chapter, "graphics_id", None):
            sids.add(chapter.graphics_id)
        if getattr(project, "project_editor_id", None):
            sids.add(project.project_editor_id)
        if sids:
            for s in db.query(_SP).filter(_SP.id.in_(list(sids))).all():
                if s.user_id:
                    ids.add(s.user_id)
    except Exception:
        pass
    return ids


def _chapter_pair_user_ids(db, project, chapter, pair):
    """Sirf iss PAIR ke participants (+ PM/Admin oversight) ki user-ids — taaki private pair ka
    message snippet doosre logon ki notification me leak na ho."""
    ids = set()
    try:
        for u in db.query(User).filter(User.role.in_(["admin", "production_manager"]),
                                       User.is_active == True).all():
            ids.add(u.id)   # PM/Admin har pair ke oversight me
    except Exception:
        pass
    def _teacher_ids():
        s = set()
        try:
            tp = _teacher_profile(db, project.teacher_id)
            if tp and tp.user_id:
                s.add(tp.user_id)
            for cid2 in (_collab_extra_ids(project) or []):
                ctp = db.query(TeacherProfile).filter(TeacherProfile.id == cid2).first()
                if ctp and ctp.user_id:
                    s.add(ctp.user_id)
        except Exception:
            pass
        return s
    def _staff_uid(sid):
        if not sid:
            return None
        try:
            from models import ProductionStaffProfile as _SP
            s = db.query(_SP).filter(_SP.id == sid).first()
            return s.user_id if s else None
        except Exception:
            return None
    ed_uid = _staff_uid(getattr(chapter, "editor_id", None)) or _staff_uid(getattr(project, "project_editor_id", None))
    gf_uid = _staff_uid(getattr(chapter, "graphics_id", None))
    if pair in ("creator", "te_ed", "te_gf"):
        ids |= _teacher_ids()
    if pair in ("editor", "te_ed", "ed_gf") and ed_uid:
        ids.add(ed_uid)
    if pair in ("internal", "te_gf", "ed_gf") and gf_uid:
        ids.add(gf_uid)
    return ids


def _notify_chapter_chat(db, project, chapter, author_id, author_name, message, pair=""):
    label = (getattr(chapter, "title", "") or "").strip() or (project.title or project.subject or "chapter")
    body = "%s: %s" % (author_name or "Someone", (message or "")[:120])
    link = "chap:%d" % int(getattr(chapter, "id", 0) or 0)   # frontend notifLinkOpen() isse exact chapter kholta hai
    pair = (pair or "").strip()
    recipients = (_chapter_pair_user_ids(db, project, chapter, pair)
                  if pair in _CHAP_PAIRS else _chapter_chat_user_ids(db, project, chapter))
    for uid in recipients:
        if uid and uid != author_id:
            try:
                _vt_notify(db, uid, "Chapter chat — %s" % label, body, link=link)
            except Exception:
                pass


def _chat_resolve_urls(db, t, payload, user):
    """Chat message ke attachments resolve karo. Pehle se resolved attachment_url, ya up to 8
    inline images (base64/url) — SAARI preserve hoti hain (pehle sirf [:1] rakhi jaati thi)."""
    direct = (payload.get("attachment_url") or "").strip()
    if direct:
        return [direct]
    imgs = payload.get("images") or ([payload.get("attachment")] if payload.get("attachment") else [])
    imgs = [i for i in (imgs or []) if i]
    if not imgs:
        return []
    try:
        import production_core as pc
        return pc.save_images(db, t, imgs[:8], "chat", None, user, return_urls=True) or []
    except Exception:
        return []


def _chat_access_ok(db, user, c=None, pid=None):
    """CENTRAL participant check for project/chapter chat + timeline (defense-in-depth on top of
    the per-portal route guards). PM/Admin: full. Teacher: own/collaborator project only. Editor:
    own chapter OR whole-project-editor. Graphics: own chapter only. YouTuber: only genuine
    publishing-stage work (ready/uploaded/completed). ANY other / unknown role -> DENY."""
    role = (getattr(user, "role", "") or "")
    if role in ("admin", "production_manager"):
        return True
    pid = pid or (getattr(c, "task_id", None) if c is not None else None)
    t = db.query(VideoTask).filter(VideoTask.id == int(pid or 0)).first() if pid else None
    if role == "teacher":
        try:
            from teacher_routes import get_teacher_profile as _gtp
            tp = _gtp(user, db)
            if tp and t and (getattr(t, "teacher_id", None) == tp.id or tp.id in _collab_all_ids(t)):
                return True
        except Exception:
            pass
        return False
    if role == "youtuber":
        # YouTubers carry a YouTuberProfile (not a ProductionStaffProfile) and only touch
        # publishing-stage work -> judge purely by lifecycle, not by staff assignment.
        from models import VideoTaskChapter as _VC
        if c is not None:
            return _chapter_lifecycle(c) in ("ready_for_youtube", "uploaded", "completed")
        # project-level: allowed ONLY if the project has at least one genuine publishing-stage
        # chapter (otherwise a YouTuber has no business in that project's chat yet).
        if not pid:
            return False
        for x in db.query(_VC).filter(_VC.task_id == int(pid)).all():
            if _chapter_lifecycle(x) in ("ready_for_youtube", "uploaded", "completed"):
                return True
        return False
    if role in ("editor", "graphics"):
        import production_core as _pc
        sp = None
        try:
            sp = _pc.staff_profile(db, user)
        except Exception:
            sp = None
        if not sp:
            return False
        from models import VideoTaskChapter as _VC
        if role == "editor":
            if c is not None:
                return (getattr(c, "editor_id", None) == sp.id) or (sp.id in _pc.collab_editor_ids(c)) or bool(t and getattr(t, "project_editor_id", None) == sp.id)
            if t and getattr(t, "project_editor_id", None) == sp.id:
                return True
            return db.query(_VC).filter(_VC.task_id == int(pid or 0),
                                        or_(_VC.editor_id == sp.id,
                                            _VC.collab_editor_ids.like("%" + str(sp.id) + "%"))).first() is not None
        if role == "graphics":
            if c is not None:
                return getattr(c, "graphics_id", None) == sp.id
            return db.query(_VC).filter(_VC.task_id == int(pid or 0), _VC.graphics_id == sp.id).first() is not None
    # DENY by default — no permissive fall-through for unknown/unexpected roles (students, etc.).
    return False


def _assert_chat_access(db, user, c=None, pid=None):
    if not _chat_access_ok(db, user, c=c, pid=pid):
        raise HTTPException(403, "You don't have access to this conversation")


def project_chat_get(db, user, pid):
    """Shared list + presence for a project chat (any participant portal)."""
    _project_or_404(db, pid)
    _assert_chat_access(db, user, pid=pid)
    _vtc_mark_read(db, user, pid, "project")
    _chat_touch(db, user, pid, "project")
    return {"comments": _vtc_list_v(db, pid, "project", getattr(user, "id", None)),
            "presence": _chat_other_presence(db, getattr(user, "id", None), pid, "project")}


def project_chat_add(db, user, pid, payload, role):
    t = _project_or_404(db, pid)
    _assert_chat_access(db, user, pid=pid)
    urls = _chat_resolve_urls(db, t, payload, user)
    msg = (payload.get("message") or "")
    made = []
    if not urls:
        c = _vtc_add(db, pid, user, msg, role, attachment_url="", audience="project")
        if c:
            made.append(c)
    else:
        for i, u in enumerate(urls):   # har image ek alag message — saari preserve
            c = _vtc_add(db, pid, user, (msg if i == 0 else ""), role, attachment_url=u, audience="project")
            if c:
                made.append(c)
    try:
        _chat_touch(db, user, pid, "project", typing=False)
    except Exception:
        pass
    if not made:
        raise HTTPException(400, "Message cannot be empty")
    try:
        _notify_project_chat(db, t, getattr(user, "id", None),
                             getattr(user, "name", ""), made[0].message)
    except Exception:
        pass
    db.commit()
    return {"ok": True, "comment": _vtc_out(db, made[0])}


def project_chat_ping(db, user, pid, typing=False):
    _assert_chat_access(db, user, pid=pid)
    _chat_touch(db, user, pid, "project", typing=bool(typing))
    return {"presence": _chat_other_presence(db, getattr(user, "id", None), pid, "project")}


@router.get("/teacher/projects/{pid}/chat")
def vt_teacher_project_chat(pid: int, db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    return project_chat_get(db, current_user, pid)


@router.post("/teacher/projects/{pid}/chat")
def vt_teacher_project_chat_add(pid: int, payload: dict = Body(...),
                                db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    return project_chat_add(db, current_user, pid, payload, "teacher")


@router.post("/teacher/projects/{pid}/chat-ping")
def vt_teacher_project_chat_ping(pid: int, payload: dict = Body(default={}),
                                 db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    return project_chat_ping(db, current_user, pid, typing=bool((payload or {}).get("typing")))


# ===== Phase 2c: PER-CHAPTER chat (audience = "chap<cid>") — no schema change =====
def _chapter_row(db, cid):
    from models import VideoTaskChapter as _VC
    c = db.query(_VC).filter(_VC.id == int(cid)).first()
    if not c:
        raise HTTPException(404, "Chapter not found")
    return c


# Per-chapter PAIR channels (task chat jaise alag-alag conversations, chapter ke andar).
# audience = "chap<cid>_<pair>". Bina pair ke "chap<cid>" = purana shared thread (back-compat).
#   creator  = PM <-> Teacher      editor   = PM <-> Editor      internal = PM <-> Graphics
#   te_ed    = Teacher <-> Editor  te_gf    = Teacher <-> Graphics  ed_gf  = Editor <-> Graphics
_CHAP_PAIRS = ("creator", "editor", "internal", "te_ed", "te_gf", "ed_gf")
_PAIR_ROLES = {
    "creator":  {"teacher", "production_manager", "admin"},
    "editor":   {"editor", "production_manager", "admin"},
    "internal": {"graphics", "production_manager", "admin"},
    "te_ed":    {"teacher", "editor", "production_manager", "admin"},
    "te_gf":    {"teacher", "graphics", "production_manager", "admin"},
    "ed_gf":    {"editor", "graphics", "production_manager", "admin"},
}


def _chap_aud(cid, pair=None):
    base = "chap%d" % int(cid)
    pair = (pair or "").strip()
    return (base + "_" + pair) if (pair in _CHAP_PAIRS) else base


def _assert_chapter_pair(user, pair):
    """Pair thread tabhi khulega jab viewer uss pair ka member ho (ya PM/Admin oversight).
    Chapter-level access already _assert_chat_access se check ho chuka hota hai."""
    pair = (pair or "").strip()
    if not pair:
        return
    if pair not in _CHAP_PAIRS:
        raise HTTPException(400, "Unknown conversation")
    role = (getattr(user, "role", "") or "")
    if role in ("admin", "production_manager"):
        return
    if role not in _PAIR_ROLES.get(pair, set()):
        raise HTTPException(403, "You don't have access to this conversation")


def chapter_chat_get(db, user, cid, pair=""):
    c = _chapter_row(db, cid)
    _assert_chat_access(db, user, c=c)
    _assert_chapter_pair(user, pair)
    pid = c.task_id
    aud = _chap_aud(cid, pair)
    _vtc_mark_read(db, user, pid, aud)
    _chat_touch(db, user, pid, aud)
    return {"comments": _vtc_list_v(db, pid, aud, getattr(user, "id", None)),
            "presence": _chat_other_presence(db, getattr(user, "id", None), pid, aud),
            "chapter_title": (c.title or "")}


def chapter_chat_add(db, user, cid, payload, role, pair=""):
    c = _chapter_row(db, cid)
    _assert_chat_access(db, user, c=c)
    _assert_chapter_pair(user, pair)
    pid = c.task_id
    aud = _chap_aud(cid, pair)
    t = _project_or_404(db, pid)
    urls = _chat_resolve_urls(db, t, payload, user)
    msg = (payload.get("message") or "")
    made = []
    if not urls:
        cc = _vtc_add(db, pid, user, msg, role, attachment_url="", audience=aud)
        if cc:
            made.append(cc)
    else:
        for i, u in enumerate(urls):   # har image ek alag message — saari preserve
            cc = _vtc_add(db, pid, user, (msg if i == 0 else ""), role, attachment_url=u, audience=aud)
            if cc:
                made.append(cc)
    try:
        _chat_touch(db, user, pid, aud, typing=False)
    except Exception:
        pass
    if not made:
        raise HTTPException(400, "Message cannot be empty")
    try:
        _notify_chapter_chat(db, t, c, getattr(user, "id", None),
                             getattr(user, "name", ""), made[0].message, pair=pair)
    except Exception:
        pass
    db.commit()
    return {"ok": True, "comment": _vtc_out(db, made[0])}


def chapter_chat_ping(db, user, cid, typing=False, pair=""):
    c = _chapter_row(db, cid)
    _assert_chat_access(db, user, c=c)
    _assert_chapter_pair(user, pair)
    aud = _chap_aud(cid, pair)
    _chat_touch(db, user, c.task_id, aud, typing=bool(typing))
    return {"presence": _chat_other_presence(db, getattr(user, "id", None), c.task_id, aud)}


def chapter_timeline(db, cid, user=None):
    """A chapter's timeline. Prefers the persistent event_log (restart-safe, written by
    set_chapter_state); falls back to synthesizing from timestamps for legacy chapters."""
    import production_core as pc
    c = _chapter_row(db, cid)
    if user is not None:
        _assert_chat_access(db, user, c=c)
    # persistent events (survive refresh/restart) take precedence
    try:
        log = json.loads(getattr(c, "event_log", "") or "[]")
    except Exception:
        log = []
    if isinstance(log, list) and log:
        _RL = {"production_manager": "Production Manager", "admin": "Admin", "teacher": "Teacher",
               "editor": "Editor", "graphics": "Graphics", "youtuber": "YouTuber"}
        ev = []
        for e in log:
            if not isinstance(e, dict):
                continue
            lbl = CHAPTER_STATE_LABELS.get(e.get("kind", ""), e.get("kind", ""))
            if e.get("note"):
                lbl += ": " + e.get("note")
            by = (e.get("by") or ""); br = (e.get("by_role") or "")
            # append the actor only when the note doesn't already name them
            if by and by.lower() not in lbl.lower():
                lbl += " — " + by + ((" · " + _RL.get(br, br)) if br else "")
            ev.append({"label": lbl, "at": e.get("at", ""), "by": by, "by_role": br})
        return {"title": (c.title or "Chapter"), "events": ev}
    ev = []
    def _add(label, at):
        if at:
            ev.append({"label": label, "at": pc._dt(at)})
    _add("Video submitted", getattr(c, "submitted_at", None))
    rs = (getattr(c, "review_status", "") or "")
    if rs == "approved":
        _add("Approved by PM/Admin", getattr(c, "reviewed_at", None))
    elif rs == "changes":
        _add("Changes requested", getattr(c, "reviewed_at", None))
    _add("Editor assigned", getattr(c, "assigned_at", None))
    _add("Editing started", getattr(c, "editing_started_at", None))
    _add("Edited & submitted", getattr(c, "edited_at", None))
    if (getattr(c, "edit_status", "") or "") == "uploaded":
        _add("Marked uploaded", getattr(c, "changed_at", None))
    return {"title": (c.title or "Chapter"), "events": ev}


def _assert_teacher_chapter(db, current_user, cid):
    """AUTHZ: a teacher may touch a chapter only if they are the project's creator/collaborator.
    Never trust a bare chapter id — return 403 otherwise."""
    from teacher_routes import get_teacher_profile as _gtp
    c = _chapter_row(db, cid)
    tp = _gtp(current_user, db)
    if not tp:
        raise HTTPException(403, "Not a teacher")
    t = db.query(VideoTask).filter(VideoTask.id == c.task_id).first()
    if not t:
        raise HTTPException(404, "Project not found")
    ok = (getattr(t, "teacher_id", None) == tp.id)
    if not ok:
        try:
            ok = tp.id in _collab_all_ids(t)
        except Exception:
            ok = False
    if not ok:
        raise HTTPException(403, "You don't have access to this chapter")
    return c


@router.get("/teacher/chapters/{cid}/chat")
def vt_teacher_chapter_chat(cid: int, pair: str = "", db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    _assert_teacher_chapter(db, current_user, cid)
    return chapter_chat_get(db, current_user, cid, pair=pair)


@router.post("/teacher/chapters/{cid}/chat")
def vt_teacher_chapter_chat_add(cid: int, pair: str = "", payload: dict = Body(...),
                                db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    _assert_teacher_chapter(db, current_user, cid)
    return chapter_chat_add(db, current_user, cid, payload, "teacher", pair=pair)


@router.post("/teacher/chapters/{cid}/chat-ping")
def vt_teacher_chapter_chat_ping(cid: int, pair: str = "", payload: dict = Body(default={}),
                                 db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    _assert_teacher_chapter(db, current_user, cid)
    return chapter_chat_ping(db, current_user, cid, typing=bool((payload or {}).get("typing")), pair=pair)


@router.get("/teacher/chapters/{cid}/timeline")
def vt_teacher_chapter_timeline(cid: int, db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    _assert_teacher_chapter(db, current_user, cid)
    return chapter_timeline(db, cid)


# ===== Teacher reviews the EDITOR'S edited project video (approve / request changes) =====
def _teacher_can_review_chapter(db, current_user, c):
    """Teacher must be the creator (or a collaborator) of the chapter's project."""
    from teacher_routes import get_teacher_profile as _gtp
    tp = _gtp(current_user, db)
    if not tp:
        raise HTTPException(403, "Not a teacher")
    t = db.query(VideoTask).filter(VideoTask.id == c.task_id).first()
    if not t:
        raise HTTPException(404, "Project not found")
    ok = (getattr(t, "teacher_id", None) == tp.id)
    if not ok:
        try:
            ok = tp.id in _collab_all_ids(t)
        except Exception:
            ok = False
    if not ok:
        raise HTTPException(403, "This project is not yours to review")
    return t


@router.post("/teacher/chapters/{cid}/review-approve")
def vt_teacher_chapter_review_approve(cid: int, payload: dict = Body(default={}),
                                      db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    import production_core as _pc
    c = _chapter_row(db, cid)
    if (getattr(c, "edit_state", "") or "") != "edited":
        raise HTTPException(400, "This video is not ready for review yet")
    t = _teacher_can_review_chapter(db, current_user, c)
    try:
        _r = int(payload.get("rating") or 0)
    except Exception:
        _r = 0
    c.edit_review_status = "approved"
    c.edit_reviewer_name = getattr(current_user, "name", "") or ""
    if _r:
        c.edit_review_rating = max(1, min(5, _r))
    _note = (payload.get("note") or payload.get("message") or "").strip()
    if _note:
        c.edit_review_note = _note[:600]
    # record in the per-chapter chat so the editor + PM see the teacher's note
    if _note:
        try:
            _vtc_add(db, c.task_id, current_user,
                     "Teacher approved the edited video." + ("\n" + _note if _note else ""),
                     "teacher", "", _chap_aud(cid))
        except Exception:
            pass
    try:
        _pc.notify_pms(db, "Teacher approved an edited video",
                       f'{getattr(current_user,"name","Teacher")} approved the edit of "{c.title}".',
                       "video_review", link=str(c.task_id))
    except Exception:
        pass
    db.commit()
    return {"ok": True, "edit_review_status": c.edit_review_status,
            "edit_review_rating": c.edit_review_rating}


@router.post("/teacher/chapters/{cid}/review-changes")
def vt_teacher_chapter_review_changes(cid: int, payload: dict = Body(...),
                                      db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    import production_core as _pc
    from models import ProductionStaffProfile
    c = _chapter_row(db, cid)
    if (getattr(c, "edit_state", "") or "") != "edited":
        raise HTTPException(400, "This video is not ready for review yet")
    t = _teacher_can_review_chapter(db, current_user, c)
    note = (payload.get("note") or payload.get("message") or "").strip()
    if not note:
        raise HTTPException(400, "Please add a short note about the changes you want")
    c.edit_review_status = "changes"
    c.edit_reviewer_name = getattr(current_user, "name", "") or ""
    c.edit_review_note = note[:600]
    # seed the chapter chat with the teacher's change note (editor + PM both see it)
    try:
        _vtc_add(db, c.task_id, current_user,
                 "Teacher wants changes in the edited video:\n" + note, "teacher", "", _chap_aud(cid))
    except Exception:
        pass
    # notify PMs + the editor (PM formally decides the send-back, like a task)
    try:
        _pc.notify_pms(db, "Teacher wants changes in an edited video",
                       f'{getattr(current_user,"name","Teacher")} on "{c.title}": {note[:120]}',
                       "video_review", link=str(c.task_id))
        if getattr(c, "editor_id", None):
            sp = db.query(ProductionStaffProfile).filter(ProductionStaffProfile.id == c.editor_id).first()
            if sp and sp.user_id:
                _pc.notify(db, sp.user_id, "Teacher wants changes",
                           f'"{c.title}": {note[:140]}', "video_review", link=str(c.task_id))
    except Exception:
        pass
    db.commit()
    return {"ok": True, "edit_review_status": c.edit_review_status}


@router.get("/admin/video-tasks/{task_id}/comments", dependencies=[Depends(_admin_section_guard)])
def vt_admin_comments(task_id: int, db: Session = Depends(get_db), _=Depends(get_admin)):
    """All chat messages on a task — admin sees every thread (creator, editor, internal, project)."""
    return {"comments": _vtc_list(db, task_id)}


@router.post("/admin/video-tasks/{task_id}/comments", dependencies=[Depends(_admin_section_guard)])
def vt_admin_comment_add(task_id: int, payload: dict = Body(...),
                         db: Session = Depends(get_db), me=Depends(get_admin)):
    t = db.query(VideoTask).filter(VideoTask.id == task_id).first()
    if not t:
        raise HTTPException(404, "Task not found")
    # admin can message anyone on the task: teacher (creator), editor, graphics (internal),
    # or step into a direct-pair thread (te_ed / te_gf / ed_gf) for oversight.
    _aud = (payload.get("audience") or "creator").strip().lower()
    if _aud not in ("creator", "editor", "internal", "te_ed", "te_gf", "ed_gf"):
        _aud = "creator"
    c = _vtc_add(db, task_id, me, payload.get("message"), "admin", audience=_aud, ref_task_id=payload.get("ref_task_id"))
    if not c:
        raise HTTPException(400, "Message cannot be empty")
    if _aud in _PAIR_AUDS:
        try:
            for oid in _pair_members(db, task_id, _aud, getattr(me, "id", None)):
                _vt_notify(db, oid, "Admin messaged on a video",
                           f'Message on "{t.title}": {c.message[:120]}', "pair_chat", link=str(task_id))
        except Exception:
            pass
        db.commit()
        return {"ok": True, "comment": _vtc_out(db, c), "audience": _aud}
    try:
        if _aud == "creator":
            # notify the creator (and collaborators) that the manager replied
            for tid in _collab_all_ids(t):
                tp = _teacher_profile(db, tid)
                if tp and tp.user_id:
                    _vt_notify(db, tp.user_id, "Manager replied on your video task",
                               f'Message on "{t.title}": {c.message[:120]}',
                               "video_task", link=str(task_id))
        else:
            from models import ProductionStaffProfile as _SP
            _sid = t.editor_id if _aud == "editor" else t.graphics_id
            if _sid:
                s = db.query(_SP).filter(_SP.id == _sid).first()
                if s and s.user_id:
                    _vt_notify(db, s.user_id, "Admin messaged you on a task",
                               f'Message on "{t.title}": {c.message[:120]}',
                               "video_task", link=str(task_id))
    except Exception:
        pass
    db.commit()
    return {"ok": True, "comment": _vtc_out(db, c), "audience": _aud}


def _vt_notify_UNUSED(db, user_id, title, message, ntype="video_task", link=None):
    pass


_TP_CACHE = {"t": 0.0, "map": {}}   # legacy (ab use nahi — cross-request ORM cache DetachedInstanceError deta tha)


def _teacher_profile(db, tid):
    """REQUEST-scoped cache (db session par). Pehle module-level _TP_CACHE ORM objects
    ko requests ke beech cache karta tha -> session band hone par woh detach ho jaate the
    -> tp.user_id/tp.subjects access par DetachedInstanceError (baar-baar crash + slow).
    Ab cache db session ke saath hi jeeta/marta hai: ek request me har teacher ek hi baar
    load (N+1 nahi), aur object hamesha live session se bandha (kabhi detached nahi)."""
    if not tid:
        return None
    cache = getattr(db, "_tp_req_cache", None)
    if cache is None:
        cache = {}
        try:
            db._tp_req_cache = cache
        except Exception:
            cache = None
    if cache is not None and tid in cache:
        return cache[tid]
    tp = db.query(TeacherProfile).filter(TeacherProfile.id == tid).first()
    if cache is not None:
        cache[tid] = tp
    return tp


def _teacher_name(db, tid):
    """Request-scoped name cache — session ke saath. Detach-safe + no per-task N+1."""
    if not tid:
        return ""
    cache = getattr(db, "_tn_req_cache", None)
    if cache is None:
        cache = {}
        try:
            db._tn_req_cache = cache
        except Exception:
            cache = None
    if cache is not None and tid in cache:
        return cache[tid]
    tp = _teacher_profile(db, tid)
    name = ""
    if tp:
        u = db.query(User).filter(User.id == tp.user_id).first()
        name = (u.name if u else "") or ""
    if cache is not None:
        cache[tid] = name
    return name

def _all_teacher_names(db):
    """Ek hi query me saare teacher names (tid -> name) — task list me per-task
    _teacher_name (N+1, 2 query/task) ki jagah. Task Manager fast."""
    m = {}
    try:
        for tp_id, name in (db.query(TeacherProfile.id, User.name)
                            .join(User, TeacherProfile.user_id == User.id).all()):
            m[tp_id] = name or ""
    except Exception:
        pass
    return m


def _seed_channels(db):
    if db.query(VideoChannel).count() == 0:
        for n in DEFAULT_CHANNELS:
            db.add(VideoChannel(name=n))
        db.commit()


def _seed_types(db):
    if db.query(VideoType).count() == 0:
        for i, n in enumerate(DEFAULT_TYPES):
            sc = "recorded" if n == "Short Video" else "both"
            db.add(VideoType(name=n, sort=i, streaming_scope=sc))
        db.commit()
    # Purane installs: Short Video ko EK baar 'recorded' tag karo (Live me na dikhe).
    # Flag se — taaki admin baad me badle to dobara override na ho.
    try:
        from models import AppSetting
        flag = db.query(AppSetting).filter(AppSetting.key == "vt_sv_scoped").first()
        if not flag:
            sv = db.query(VideoType).filter(VideoType.name == "Short Video").first()
            if sv and (getattr(sv, "streaming_scope", "both") or "both") == "both":
                sv.streaming_scope = "recorded"
            db.add(AppSetting(key="vt_sv_scoped", value="1"))
            db.commit()
    except Exception:
        db.rollback()


def _vt_sweep(db):
    """Deadline reminders — idempotent (flags se sirf ek baar jaate hain).
    Kabhi bhi caller ka main operation fail nahi hone deta.
    THROTTLE: har list call par nahi — 90s me ek baar (Task Manager fast)."""
    try:
        import time as _t
        _last = globals().get("_VT_SWEEP_LAST", 0)
        if _t.time() - _last < 90:
            return
        globals()["_VT_SWEEP_LAST"] = _t.time()
        _vt_sweep_inner(db)
    except Exception:
        db.rollback()


def _vt_sweep_inner(db, *, admin=False):
    now = _now_ist()
    if admin:
        # Skip future, undated and already warned tasks. Resolve the recipients
        # in the same read and never load thumbnails or staff profile images.
        from sqlalchemy import and_
        from sqlalchemy.orm import load_only
        acts = (db.query(VideoTask, TeacherProfile.user_id)
                .join(TeacherProfile, TeacherProfile.id == VideoTask.teacher_id)
                .options(load_only(VideoTask.id, VideoTask.title, VideoTask.deadline,
                                   VideoTask.warned_24h, VideoTask.warned_overdue))
                .filter(VideoTask.status == "assigned", NOT_YOUTUBER,
                        or_(and_(VideoTask.deadline < now, VideoTask.warned_overdue.isnot(True)),
                            and_(VideoTask.deadline > now, VideoTask.deadline <= now + timedelta(days=1),
                                 VideoTask.warned_24h.isnot(True)))).all())
    else:
        tasks = db.query(VideoTask).filter(VideoTask.status == "assigned", NOT_YOUTUBER).all()
        acts = ((task, None) for task in tasks)
    changed = False
    for t, uid in acts:
        if not t.deadline:
            continue
        secs = (t.deadline - now).total_seconds()
        if not admin:
            tp = _teacher_profile(db, t.teacher_id)
            uid = tp.user_id if tp else None
        if not uid:
            continue
        if 0 < secs <= 86400 and not t.warned_24h:
            t.warned_24h = True
            _vt_notify(db, uid, "⏰ Deadline Reminder — Video Task",
                       f'Your video task "{t.title}" is due in less than 24 hours. '
                       f'Please record the video and submit the drive link before the deadline.')
            changed = True
        if secs < 0 and not t.warned_overdue:
            t.warned_overdue = True
            _vt_notify(db, uid, "Video Task Delayed",
                       f'Your video task "{t.title}" has crossed its deadline. '
                       f'Repeated delays may affect your payout. Please submit the video link at the earliest.')
            changed = True
    if changed:
        db.commit()


def _collab_extra_ids(t):
    """Task ke ADDITIONAL (collab) teacher ids — primary ke alawa."""
    import json as _j
    try:
        v = _j.loads(t.collab_teacher_ids) if getattr(t, "collab_teacher_ids", "") else []
        return [int(x) for x in v if x]
    except Exception:
        return []


def _collab_all_ids(t):
    """Primary + collab teacher ids (unique, order preserved)."""
    ids = [t.teacher_id] if t.teacher_id else []
    for i in _collab_extra_ids(t):
        if i not in ids:
            ids.append(i)
    return ids


def _collab_vmap(t):
    import json as _j
    try:
        return _j.loads(t.collab_verified) if getattr(t, "collab_verified", "") else {}
    except Exception:
        return {}


def _collab_ncmap(t):
    """Per-teacher 'task not completed' map {teacher_id_str: True} — collab task me kisi
    ek teacher ne apna kaam nahi kiya to sirf usko not-completed mark karte hain."""
    import json as _j
    try:
        return _j.loads(t.collab_not_completed) if getattr(t, "collab_not_completed", "") else {}
    except Exception:
        return {}


def _vt_prefs(t):
    import json as _j
    raw = (getattr(t, "proposal_refs", "") or "").strip()
    if raw.startswith("["):
        try:
            v = _j.loads(raw)
            if isinstance(v, list):
                return [x for x in v if x]
        except Exception:
            pass
    return []


def _vt_pslides(t):
    import json as _j
    raw = (getattr(t, "proposal_slides", "") or "").strip()
    if raw.startswith("["):
        try:
            v = _j.loads(raw)
            if isinstance(v, list):
                return [x for x in v if isinstance(x, dict) and x.get("url")]
        except Exception:
            pass
    s = getattr(t, "proposal_slide", "") or ""
    return [{"url": s, "name": getattr(t, "proposal_slide_name", "") or "slide"}] if s else []


def _thumb_id_set(db, ids):
    """Set of task-ids that HAVE a thumbnail — base64 content load kiye bina (sirf existence)."""
    out = set()
    ids = [int(x) for x in set(ids or []) if x]
    if not ids:
        return out
    try:
        from sqlalchemy import text, bindparam
        rows = db.execute(text(
            "SELECT id FROM video_tasks WHERE id IN :ids "
            "AND thumbnail_b64 IS NOT NULL AND thumbnail_b64 <> ''"
        ).bindparams(bindparam("ids", expanding=True)), {"ids": ids}).fetchall()
        out = {r[0] for r in rows}
    except Exception:
        out = set()
    return out


def _vt_batch_maps(db, ids, *, skip_history=False, prefer_delivered=False):
    """N+1 KILLER: _task_out ke saare per-task lookups ko EK-EK batched query me badal deta hai.
    Returns (cc_map, staff_map, gt_map, ev_map):
      cc_map   {task_id: comment_count}          — creator-visible comments ka count
      staff_map{production_staff_profile_id: name} — editor/graphics/collab-editor naam
      gt_map   {task_id: latest GraphicsTask}     — thumbnail/graphics info
      ev_map   {task_id: [ProductionEvent...]}    — status-history timeline (sorted asc)
    Pehle ye sab har task ke liye alag query karte the -> 100-300 tasks = hazaaron queries =
    30-45s. Ab total ~4 queries. staff_map hamesha poora (chhota table) banta hai."""
    ids = [int(x) for x in set(ids or []) if x]
    cc_map, staff_map, gt_map, ev_map = {}, {}, {}, {}
    # staff_map — ProductionStaffProfile.id -> User.name (poora table, bina .user lazy-load ke)
    try:
        from models import ProductionStaffProfile as _PSP, User as _U
        for _sid, _nm in db.query(_PSP.id, _U.name).join(_U, _U.id == _PSP.user_id).all():
            staff_map[_sid] = _nm or ""
    except Exception:
        staff_map = {}
    if not ids:
        return cc_map, staff_map, gt_map, ev_map
    # comment counts — ek GROUP BY query
    try:
        from sqlalchemy import func as _f
        rows = (db.query(VideoTaskComment.task_id, _f.count(VideoTaskComment.id))
                .filter(VideoTaskComment.task_id.in_(ids),
                        or_(VideoTaskComment.audience == None, VideoTaskComment.audience == "",
                            VideoTaskComment.audience == "creator"))
                .group_by(VideoTaskComment.task_id).all())
        cc_map = {tid: cnt for tid, cnt in rows}
    except Exception:
        cc_map = {}
    # latest GraphicsTask per task — id asc iterate, overwrite -> final = highest id (latest)
    try:
        from models import GraphicsTask as _GT
        for g in (db.query(_GT.id, _GT.task_id, _GT.status, _GT.deadline,
                           _GT.graphics_id, _GT.thumbnail_url, _GT.drive_link)
                  .filter(_GT.task_id.in_(ids)).order_by(_GT.id.asc())):
            # Teachers must retain the last usable delivery while the next revision is pending.
            if prefer_delivered and g.task_id in gt_map:
                prev = gt_map[g.task_id]
                final = ("approved", "done", "credited", "completed", "uploaded", "finalized")
                if (prev.status in final and (prev.thumbnail_url or prev.drive_link)
                        and not (g.status in final and (g.thumbnail_url or g.drive_link))):
                    continue
            gt_map[g.task_id] = g
    except Exception:
        gt_map = {}
    if skip_history:
        return cc_map, staff_map, gt_map, ev_map
    # saare ProductionEvents ek query me (already sorted asc) -> per-task timeline map
    try:
        from models import ProductionEvent as _PE
        for e in (db.query(_PE).filter(_PE.task_id.in_(ids))
                  .order_by(_PE.created_at.asc(), _PE.id.asc())):
            ev_map.setdefault(e.task_id, []).append(e)
    except Exception:
        ev_map = {}
    return cc_map, staff_map, gt_map, ev_map


def _task_out(db, t, with_thumb=True, tname_map=None, cc_map=None, thumb_set=None,
              staff_map=None, gt_map=None, ev_map=None, skip_history=False, omit_media=False):
    # staff_map {production_staff_profile_id: name}, gt_map {task_id: latest GraphicsTask},
    # ev_map {task_id: [ProductionEvent...]} — list endpoints N+1 khatam karne ke liye ye maps
    # ek-ek query me bhar ke pass karte hain. None ho to purana per-task query fallback chalta hai.
    def _staff_nm(pid):
        if pid is None:
            return ""
        if staff_map is not None:
            return staff_map.get(pid, "")
        try:
            from models import ProductionStaffProfile as _PSPn
            p = db.query(_PSPn).filter(_PSPn.id == pid).first()
            return (p.user.name if p and p.user else "") or ""
        except Exception:
            return ""
    def _tn(tid):
        if tname_map is not None:
            return tname_map.get(tid, "")
        return _teacher_name(db, tid)
    # An empty batched event list means no events. None means no batch was
    # supplied and the legacy detail route must perform its own lookup.
    has_file = (t.id in thumb_set) if thumb_set is not None else bool(t.thumbnail_b64)
    now = _now_ist()
    secs_left = int((t.deadline - now).total_seconds()) if t.deadline else None
    out = {
        "id": t.id, "title": t.title, "teacher_id": t.teacher_id,
        "teacher": _tn(t.teacher_id),
        "channel_id": t.channel_id, "channel": t.channel_name or "",
        "video_type": getattr(t, "video_type", "") or "",
        "has_thumbnail": has_file or bool(t.thumbnail_link),
        "thumbnail_link": t.thumbnail_link or "",
        "reference": t.reference or "", "remarks": t.remarks or "",
        "proposal_slide": "" if omit_media else (getattr(t, "proposal_slide", "") or ""),
        "proposal_slide_name": "" if omit_media else (getattr(t, "proposal_slide_name", "") or ""),
        "proposal_refs": [] if omit_media else _vt_prefs(t),
        "proposal_slides": [] if omit_media else _vt_pslides(t),
        "proposal_media_note": (getattr(t, "proposal_media_note", "") or ""),
        "reference_video": getattr(t, "reference_video", "") or "",
        "deadline": t.deadline.strftime("%Y-%m-%dT%H:%M") if t.deadline else "",
        "deadline_nice": t.deadline.strftime("%d %b %Y, %I:%M %p") if t.deadline else "",
        "expected_deadline": (t.deadline.strftime("%Y-%m-%dT%H:%M") if (t.deadline and (t.proposal_ok or "") == "pending") else ""),
        "expected_deadline_nice": (t.deadline.strftime("%d %b %Y, %I:%M %p") if (t.deadline and (t.proposal_ok or "") == "pending") else ""),
        "seconds_left": secs_left,
        "overdue": bool(secs_left is not None and secs_left < 0 and t.status == "assigned"),
        "status": t.status,
        "proposed_by": t.proposed_by, "proposal_ok": t.proposal_ok or "",
        "is_old": bool(getattr(t, "is_old", False)),
        "submitted_link": t.submitted_link or "",
        "submitted_at": t.submitted_at.strftime("%d %b %Y, %I:%M %p") if t.submitted_at else "",
        # editing finished = the editor has submitted an edited video (edited_link set) OR the task is
        # past editing. Teacher card uses this to stop offering "Add Editing Brief" once editing is done.
        "edit_done": bool((getattr(t, "edited_link", "") or "")) or ((getattr(t, "lifecycle", "") or "") in (
            "qc_pending", "qc_changes", "ready_for_youtube", "uploaded", "completed")),
        # on_time HAMESHA current deadline se — admin ne submission ke baad deadline aage
        # kar di ho to stale 'delayed' apne aap 'on time' ho jaaye (live compute).
        "on_time": (bool(t.submitted_at <= t.deadline) if (t.submitted_at and t.deadline) else t.on_time),
        "reviewed": bool(t.reviewed),
        "review_remarks": t.review_remarks or "",
        "reject_count": t.reject_count or 0,
        "no_resubmit": bool(getattr(t, "no_resubmit", False)),
        "comment_count": (cc_map.get(t.id, 0) if cc_map is not None else db.query(VideoTaskComment).filter(
            VideoTaskComment.task_id == t.id,
            or_(VideoTaskComment.audience == None, VideoTaskComment.audience == "",
                VideoTaskComment.audience == "creator")).count()),
        "kind": getattr(t, "kind", "normal") or "normal",
        "subject": getattr(t, "subject", "") or "",
        "weekly_quota": getattr(t, "weekly_quota", 0) or 0,
        "weekly_day": getattr(t, "weekly_day", "") or "",
        "item_source": getattr(t, "item_source", "") or "",
        "streaming": getattr(t, "streaming", "") or "",
        "youtube_url": getattr(t, "youtube_url", "") or "",
        "yt_video_id": getattr(t, "yt_video_id", "") or "",
        "upload_date": (t.upload_date.strftime("%d %b %Y, %I:%M %p") if getattr(t, "upload_date", None) else ""),
        "upload_remarks": (getattr(t, "upload_remarks", "") or ""),
        "yt_views": (t.yt_views if getattr(t, "yt_views", None) is not None else None),
        "yt_views_at": t.yt_views_at.strftime("%d %b %Y, %I:%M %p") if getattr(t, "yt_views_at", None) else "",
        "created_at": t.created_at.strftime("%d %b %Y") if t.created_at else "",
        "created_date": t.created_at.strftime("%Y-%m-%d") if t.created_at else "",  # admin date-filter (machine-sortable)
        # ALWAYS use the full merged timeline (ProductionEvents + status_history) so
        # legacy/admin tasks (blank lifecycle) bhi sabhi stepwise events dikhayein —
        # deadline change, editor assign, editing, approve, upload sab. _full_hist_out
        # khud _hist_out par fall back karta hai jab kuch na ho.
        "history": [] if skip_history else _full_hist_out(db, t, events=(ev_map.get(t.id, []) if ev_map is not None else None)),
    }
    # ---- collab (multi-teacher) info
    _allids = _collab_all_ids(t)
    _vmap = _collab_vmap(t)
    _ncmap = _collab_ncmap(t)
    out["is_collab"] = len(_allids) > 1
    out["collab_teachers"] = [{"id": i, "name": _tn(i),
                               "verified": bool(_vmap.get(str(i))),
                               "primary": (i == t.teacher_id),
                               "not_completed": bool(_ncmap.get(str(i)))} for i in _allids]
    out["collab_teacher_ids"] = _collab_extra_ids(t)
    out["collab_all_verified"] = bool(_allids) and all(
        (_vmap.get(str(i)) or _ncmap.get(str(i))) for i in _allids)
    # Kisne actually submit kiya (collab me koi bhi teacher kar sakta hai). Na ho to primary.
    _sub_by = getattr(t, "submitted_by", None)
    out["submitted_by"] = _sub_by or (t.teacher_id if t.submitted_at else None)
    out["submitted_by_name"] = _tn(out["submitted_by"]) if out["submitted_by"] else ""
    if with_thumb:
        out["thumb_url"] = ("/api/vt-thumb/%d" % t.id) if has_file else ""
    # ---- thumbnail (graphics) status so the creator knows if a thumbnail is coming
    out["thumbnail_required"] = bool(getattr(t, "thumbnail_required", False))
    # ---- production assignment info (so admin/PM cards can assign editor & graphics)
    out["lifecycle"] = getattr(t, "lifecycle", "") or ""
    out["editor_id"] = getattr(t, "editor_id", None)
    out["graphics_id"] = getattr(t, "graphics_id", None)
    try:
        out["editor_name"] = _staff_nm(out["editor_id"]) if out["editor_id"] else ""
        # collab editors (2 editors on an urgent video) — staff_map se naam (per-editor query nahi)
        _cei = []
        try:
            import json as _jce3
            _raw = getattr(t, "collab_editor_ids", "") or ""
            _cei = [int(x) for x in (_jce3.loads(_raw) if _raw else []) if str(x).strip()]
        except Exception:
            _cei = []
        _cnames = []
        for _ei in _cei:
            _nm2 = _staff_nm(_ei)
            if _nm2:
                _cnames.append(_nm2)
        out["collab_editor_names"] = _cnames
        out["graphics_name"] = _staff_nm(out["graphics_id"]) if out["graphics_id"] else ""
    except Exception:
        out["editor_name"] = ""; out["graphics_name"] = ""
    # A graphics thumbnail is "final" (deliverable -> show it) once it is approved OR has moved
    # forward past approval. Earlier only "approved" counted, so the instant a video was approved
    # and its GraphicsTask advanced (done/credited) — OR a fresh next-stage GraphicsTask row was
    # spawned — the serializer reported pending=True and the already-delivered thumbnail vanished.
    _FINAL_G = ("approved", "done", "credited", "completed", "uploaded", "finalized")
    def _gfx_url(gg):
        return (getattr(gg, "thumbnail_url", "") or getattr(gg, "drive_link", "") or "") if gg else ""
    try:
        if out["thumbnail_required"] or getattr(t, "graphics_id", None):
            # gt_map (task_id -> latest GraphicsTask) diya ho to per-task query SKIP
            if gt_map is not None:
                g = gt_map.get(t.id)
            else:
                from models import GraphicsTask as _GTt
                g = db.query(_GTt).filter(_GTt.task_id == t.id).order_by(_GTt.id.desc()).first()
                # The NEWEST row may be a pending next-stage task that has no image yet. Never let
                # it hide a thumbnail that was already delivered: if the latest row isn't a final
                # one WITH a usable image, fall back to the most recent FINAL graphics row that has
                # one. (Only the non-gt_map path can do this extra lookup cheaply.)
                if (not g) or ((g.status or "") not in _FINAL_G) or (not _gfx_url(g)):
                    _gf = (db.query(_GTt)
                           .filter(_GTt.task_id == t.id, _GTt.status.in_(_FINAL_G))
                           .order_by(_GTt.id.desc()).all())
                    for _cand in _gf:
                        if _gfx_url(_cand):
                            g = _cand
                            break
            if g:
                designer = _staff_nm(getattr(g, "graphics_id", None))
                _tsecs = int((g.deadline - _now_ist()).total_seconds()) if g.deadline else None
                _gstatus = g.status or "pending"
                _gfinal = _gstatus in _FINAL_G
                _gurl = _gfx_url(g)
                # Final thumbnail but the graphics row itself stored no image (e.g. a prepared
                # thumbnail credited onto the task) -> use the task's own final thumbnail so an
                # approved thumbnail is never dropped.
                if _gfinal and not _gurl:
                    _gurl = ("/api/vt-thumb/%d" % t.id) if has_file else (t.thumbnail_link or "")
                out["thumbnail"] = {
                    "status": _gstatus,
                    "designer": designer,
                    "deadline": g.deadline.strftime("%d %b %Y, %I:%M %p") if g.deadline else "",
                    "seconds_left": _tsecs,
                    "overdue": bool(_tsecs is not None and _tsecs < 0 and not _gfinal),
                    "url": _gurl,
                    "approved": _gfinal,
                    "pending": not _gfinal,
                }
    except Exception:
        pass
    # Admin/teacher ne KHUD thumbnail upload ki ho (graphics flow ke bina) -> approved dikhao,
    # taaki admin + teacher cards pe wo waise hi dikhe jaise production pe (jahan thumbnail_b64/
    # thumbnail_link seedha use hota hai). Graphics ka thumbnail object pehle se set ho (assigned/
    # pending/approved) to OVERRIDE nahi karte -> uska apna approval flow chalta rehta hai.
    if not out.get("thumbnail"):
        _adm_url = ("/api/vt-thumb/%d" % t.id) if has_file else (t.thumbnail_link or "")
        if _adm_url:
            out["thumbnail"] = {
                "status": "approved", "designer": "", "deadline": "",
                "seconds_left": None, "overdue": False,
                "url": _adm_url, "approved": True, "pending": False,
            }
    return out


@router.get("/vt-thumb/{tid}")
def vt_thumb(tid: int, db: Session = Depends(get_db)):
    """Serve a task thumbnail as a real, browser-cacheable image instead of shipping the
    full base64 inside every task-list response (that made lists MB-sized and un-cacheable)."""
    from fastapi import Response
    from fastapi.responses import RedirectResponse
    import base64 as _b64lib
    t = db.query(VideoTask).filter(VideoTask.id == tid).first()
    raw = (getattr(t, "thumbnail_b64", "") or "") if t else ""
    link = (getattr(t, "thumbnail_link", "") or "") if t else ""
    _cc = {"Cache-Control": "public, max-age=604800"}   # browser 1 week cache -> Railway dobara hit nahi
    if not raw:
        if link:
            try: link = __import__("r2_storage").to_custom_domain(link)
            except Exception: pass
            return RedirectResponse(link, headers=_cc)
        return Response(status_code=404)
    if raw.startswith("http"):
        # R2 object -> custom domain (mvsdatabase.com) par redirect = Cloudflare FREE egress
        try: raw = __import__("r2_storage").to_custom_domain(raw)
        except Exception: pass
        return RedirectResponse(raw, headers=_cc)
    mime = "image/jpeg"; data = raw
    if raw.startswith("data:"):
        try:
            head, b64 = raw.split(",", 1)
            mime = (head.split(":", 1)[1].split(";", 1)[0]) or "image/jpeg"
            data = b64
        except Exception:
            data = raw
    try:
        img = _b64lib.b64decode(data)
    except Exception:
        return Response(status_code=404)
    return Response(content=img, media_type=mime,
                    headers={"Cache-Control": "public, max-age=604800, immutable"})


def _special_out(db, t, tname_map=None, ch_map=None,
                 cc_map=None, staff_map=None, gt_map=None, ev_map=None, thumb_set=None, summary=False, omit_media=False):
    """One Shot / Rapid Revision task — chapters ke saath progress + NEW blink."""
    out = _task_out(db, t, with_thumb=False, tname_map=tname_map, thumb_set=thumb_set, skip_history=summary, omit_media=omit_media,
                    cc_map=cc_map, staff_map=staff_map, gt_map=gt_map, ev_map=ev_map)
    if ch_map is not None:
        chs = ch_map.get(t.id, [])   # pre-fetched in one batched query by the caller
    else:
        chs = (db.query(VideoTaskChapter)
               .filter(VideoTaskChapter.task_id == t.id)
               .order_by(VideoTaskChapter.sort.asc(), VideoTaskChapter.id.asc()).all())
    lla = getattr(t, "last_link_at", None)
    asa = getattr(t, "admin_seen_at", None)
    # staff names for assigned videos (editor / graphics) + whole-project editor
    _sids = set()
    for c in chs:
        if getattr(c, "editor_id", None): _sids.add(c.editor_id)
        if getattr(c, "graphics_id", None): _sids.add(c.graphics_id)
    _pe = getattr(t, "project_editor_id", None)
    if _pe: _sids.add(_pe)
    _snm = {}
    if _sids:
        if staff_map is not None:
            # batched staff_map se naam — per-task chapter-staff query khatam
            _snm = {sid: ((staff_map.get(sid) or ("#%d" % sid))) for sid in _sids}
        else:
            try:
                from models import ProductionStaffProfile as _SP
                for s in db.query(_SP).filter(_SP.id.in_(list(_sids))).all():
                    _snm[s.id] = (s.user.name if s.user else "") or ("#%d" % s.id)
            except Exception:
                pass
    # v91: chapter-level change flag — link add/update/remove admin_seen ke baad hua ho
    # The summary keeps only the fields needed for merging legacy duplicates.
    # No per-chapter lifecycle, media or rendering data is fetched in that mode.
    out["chapters"] = ([{"title": c.title, "link": c.link or "", "review_status": _ch_review(c)}
                        for c in chs] if summary else [{
        "id": c.id, "title": c.title, "link": c.link or "",
        "submitted_at": c.submitted_at.strftime("%d %b %Y, %I:%M %p") if c.submitted_at else "",
        "edit_status": _ch_status(c),
        "review_status": _ch_review(c),
        "review_note": (getattr(c, "review_note", "") or ""),
        "editor_id": getattr(c, "editor_id", None),
        "editor_name": _snm.get(getattr(c, "editor_id", None), "") if getattr(c, "editor_id", None) else "",
        "graphics_id": getattr(c, "graphics_id", None),
        "graphics_name": _snm.get(getattr(c, "graphics_id", None), "") if getattr(c, "graphics_id", None) else "",
        "edit_state": (getattr(c, "edit_state", "") or ""),
        "lifecycle": _chapter_lifecycle(c),
        "lifecycle_label": _chapter_lifecycle_label(c),
        "youtube_url": (getattr(c, "youtube_url", "") or ""),
        "edited_link": (getattr(c, "edited_link", "") or ""),
        "edited_at": (c.edited_at.strftime("%d %b %Y, %I:%M %p") if getattr(c, "edited_at", None) else ""),
        "qc_status": (getattr(c, "qc_status", "") or ""),
        "qc_note": (getattr(c, "qc_note", "") or ""),
        "edit_review_status": (getattr(c, "edit_review_status", "") or ""),
        "edit_review_note": (getattr(c, "edit_review_note", "") or ""),
        "edit_reviewer_name": (getattr(c, "edit_reviewer_name", "") or ""),
        "edit_review_rating": (getattr(c, "edit_review_rating", None)),
        "thumbnail_link": (getattr(c, "thumbnail_link", "") or ""),
        "gfx_state": (getattr(c, "gfx_state", "") or ""),
        "vintage": (getattr(c, "vintage", "") or ""),
        "changed": bool(getattr(c, "changed_at", None) and (not asa or c.changed_at > asa)),
        "changed_at": c.changed_at.strftime("%d %b %Y, %I:%M %p") if getattr(c, "changed_at", None) else "",
    } for c in chs])
    out["project_editor_id"] = _pe
    out["project_editor_name"] = _snm.get(_pe, "") if _pe else ""
    done = sum(1 for c in chs if _ch_approved(c))
    pending = sum(1 for c in chs if _ch_review(c) == "pending")
    out["done"] = done
    out["pending"] = pending
    out["total"] = len(chs)
    out["pct"] = round(100 * done / len(chs)) if chs else 0
    out["cls"] = _subject_cls(out.get("subject") or "")
    out["is_new"] = bool(lla and (not asa or lla > asa))
    out["last_link_at"] = lla.strftime("%d %b %Y, %I:%M %p") if lla else ""
    return out


def vt_task_rank_rows(db):
    """Task completion ranking — on-time delivery rate. Collab tasks kisi ek teacher ko
    nahi, ek alag 'Collab' row me (click par saare teacher naam)."""
    from sqlalchemy.orm import defer as _defer
    from sqlalchemy import func as _f
    # photo_b64 (bada blob) list me load NAHI karte -> tez. Existence alag halki query se.
    tps = db.query(TeacherProfile).options(_defer(TeacherProfile.photo_b64)).all()
    _name = {}
    # teacher naam EK query me (pehle per-teacher User query = N+1)
    _uids = [tp.user_id for tp in tps if tp.user_id]
    _un = {}
    if _uids:
        for _uid, _nm in db.query(User.id, User.name).filter(User.id.in_(_uids)):
            _un[_uid] = _nm
    for tp in tps:
        _name[tp.id] = (_un.get(tp.user_id) or "") or ("Teacher #%d" % tp.id)
    # kis teacher ke paas photo hai — blob content load kiye bina (sirf existence), ek query
    _photo_ids = set()
    try:
        for (_pid,) in db.query(TeacherProfile.id).filter(_f.length(_f.coalesce(TeacherProfile.photo_b64, "")) > 0):
            _photo_ids.add(_pid)
    except Exception:
        _photo_ids = set()
    # SAARE ranking tasks EK query me -> per-teacher group (pehle per-teacher alag query = N+1)
    _by_tid = {}
    for _t in (db.query(VideoTask)
               .filter(VideoTask.proposal_ok != "pending", NOT_SPECIAL,
                       VideoTask.cancelled.isnot(True)).all()):
        _by_tid.setdefault(_t.teacher_id, []).append(_t)
    return _score_task_ranks(tps, _name, _photo_ids, _by_tid)


def _admin_task_ranks(db, task_rows):
    """Reuse the Admin statistics projection, never read teacher portraits."""
    tps = (db.query(TeacherProfile.id, User.name,
                    (func.length(TeacherProfile.photo_b64) > 0).label("has_photo"))
           .outerjoin(User, User.id == TeacherProfile.user_id).all())
    names = {tp.id: tp.name or ("Teacher #%d" % tp.id) for tp in tps}
    photo_ids = {tp.id for tp in tps if tp.has_photo}
    by_tid = {}
    for task in task_rows:
        by_tid.setdefault(task.teacher_id, []).append(task)
    return _score_task_ranks(tps, names, photo_ids, by_tid)


def _score_task_ranks(tps, _name, _photo_ids, _by_tid):
    rows = []
    collab_seen = set()
    collab_all = []
    for tp in tps:
        tasks = _by_tid.get(tp.id, [])
        # collab tasks alag — Collab row me jaayenge (primary ko attribute nahi)
        solo = []
        for t in tasks:
            if _collab_extra_ids(t):
                if t.id not in collab_seen:
                    collab_seen.add(t.id); collab_all.append(t)
            else:
                solo.append(t)
        if not solo:
            continue
        subs = [t for t in solo if t.submitted_at]
        done = len(subs)
        ontime = sum(1 for t in subs if _live_on_time(t))
        delayed = sum(1 for t in subs if _live_on_time(t) is False)
        not_completed = sum(1 for t in solo if t.status == "not_completed")
        pending = sum(1 for t in solo if t.status == "assigned")
        rate = round(100 * ontime / done) if done else 0
        rows.append({
            "teacher_id": tp.id,
            "name": _name.get(tp.id, "Teacher #%d" % tp.id),
            "photo": (tp.id in _photo_ids),
            "assigned": len(solo), "done": done, "pending": pending,
            "ontime": ontime, "delayed": delayed, "not_completed": not_completed, "rate": rate,
        })
    # ---- Collab aggregate row (koi individual name nahi) ----
    if collab_all:
        subs = [t for t in collab_all if t.submitted_at]
        done = len(subs)
        ontime = sum(1 for t in subs if _live_on_time(t))
        delayed = sum(1 for t in subs if _live_on_time(t) is False)
        not_completed = sum(1 for t in collab_all if t.status == "not_completed")
        pending = sum(1 for t in collab_all if t.status == "assigned")
        rate = round(100 * ontime / done) if done else 0
        cnames = set()
        for t in collab_all:
            for tid in _collab_all_ids(t):
                if tid in _name:
                    cnames.add(_name[tid])
        rows.append({
            "teacher_id": 0, "name": "Collab", "is_collab": True,
            "collab_names": sorted(cnames), "photo": False,
            "assigned": len(collab_all), "done": done, "pending": pending,
            "ontime": ontime, "delayed": delayed, "not_completed": not_completed, "rate": rate,
        })
    rows.sort(key=lambda r: (-r["rate"], -r["ontime"], -r["done"], r["name"]))
    for i, r in enumerate(rows):
        r["rank"] = i + 1
    return rows


def _parse_deadline(val):
    """'2026-07-30T18:00' (datetime-local) -> datetime. Invalid/empty -> None."""
    if not val:
        return None
    try:
        return datetime.strptime(str(val)[:16], "%Y-%m-%dT%H:%M")
    except Exception:
        return None


# =============================================================
# CHANNELS
# =============================================================
@router.get("/admin/video-channels", dependencies=[Depends(_admin_section_guard)])
def vt_list_channels(db: Session = Depends(get_db), _=Depends(get_admin)):
    _seed_channels(db)
    rows = db.query(VideoChannel).order_by(VideoChannel.id.asc()).all()
    return {"channels": [{"id": c.id, "name": c.name, "active": bool(c.active)} for c in rows]}


@router.post("/admin/video-channels", dependencies=[Depends(_admin_section_guard)])
def vt_add_channel(payload: dict = Body(...), db: Session = Depends(get_db), _=Depends(get_admin)):
    _seed_channels(db)
    name = (payload.get("name") or "").strip()
    if not name:
        raise HTTPException(400, "Channel name is required")
    if db.query(VideoChannel).filter(VideoChannel.name == name).first():
        raise HTTPException(400, "This channel already exists")
    c = VideoChannel(name=name)
    db.add(c)
    db.commit()
    return {"ok": True, "id": c.id, "name": c.name}


# =============================================================
# VIDEO TYPES (Short / Long / One Shot / Strategy ... admin add kar sakta hai)
# =============================================================
@router.get("/admin/video-types", dependencies=[Depends(_admin_section_guard)])
def vt_list_types(db: Session = Depends(get_db), _=Depends(get_admin)):
    _seed_types(db)
    from sqlalchemy import func as _vtf
    usage = dict(db.query(VideoTask.video_type, _vtf.count(VideoTask.id))
                 .filter(VideoTask.video_type != None, VideoTask.video_type != "")
                 .group_by(VideoTask.video_type).all())
    rows = db.query(VideoType).order_by(VideoType.sort.asc(), VideoType.id.asc()).all()
    return {"types": [{"id": c.id, "name": c.name, "active": bool(c.active),
                       "usage": int(usage.get(c.name, 0) or 0),
                       "streaming_scope": getattr(c, "streaming_scope", "both") or "both"} for c in rows]}


@router.post("/admin/video-types", dependencies=[Depends(_admin_section_guard)])
def vt_add_type(payload: dict = Body(...), db: Session = Depends(get_db), _=Depends(get_admin)):
    _seed_types(db)
    name = (payload.get("name") or "").strip()
    if not name:
        raise HTTPException(400, "Type name is required")
    if db.query(VideoType).filter(VideoType.name == name).first():
        raise HTTPException(400, "This type already exists")
    mx = db.query(VideoType).order_by(VideoType.sort.desc()).first()
    scope = (payload.get("streaming_scope") or "both").strip().lower()
    if scope not in ("both", "live", "recorded"):
        scope = "both"
    c = VideoType(name=name, sort=(mx.sort + 1) if mx else 0, streaming_scope=scope)
    db.add(c)
    db.commit()
    return {"ok": True, "id": c.id, "name": c.name, "streaming_scope": scope}


@router.post("/admin/video-types/{type_id}", dependencies=[Depends(_admin_section_guard)])
def vt_update_type(type_id: int, payload: dict = Body(...),
                   db: Session = Depends(get_db), _=Depends(get_admin)):
    c = db.query(VideoType).filter(VideoType.id == type_id).first()
    if not c:
        raise HTTPException(404, "Type not found")
    _nm = (payload.get("name") or "").strip()
    if _nm and _nm != c.name:
        if db.query(VideoType).filter(VideoType.name == _nm, VideoType.id != type_id).first():
            raise HTTPException(400, "Another type already has this name")
        c.name = _nm
    if payload.get("streaming_scope") is not None:
        sc = (payload.get("streaming_scope") or "both").strip().lower()
        c.streaming_scope = sc if sc in ("both", "live", "recorded") else "both"
    if payload.get("active") is not None:
        c.active = bool(payload.get("active"))
    db.commit()
    return {"ok": True, "id": c.id, "streaming_scope": getattr(c, "streaming_scope", "both")}


@router.get("/teacher/video-channels")
def vt_teacher_channels(db: Session = Depends(get_db), _=Depends(get_teacher)):
    _seed_channels(db)
    rows = (db.query(VideoChannel).filter(VideoChannel.active == True)
            .order_by(VideoChannel.id.asc()).all())
    return {"channels": [{"id": c.id, "name": c.name} for c in rows]}


@router.get("/teacher/video-types")
def vt_teacher_types(db: Session = Depends(get_db), _=Depends(get_teacher)):
    _seed_types(db)
    rows = (db.query(VideoType).filter(VideoType.active == True)
            .order_by(VideoType.sort.asc(), VideoType.id.asc()).all())
    return {"types": [{"id": c.id, "name": c.name,
                       "streaming_scope": getattr(c, "streaming_scope", "both") or "both"} for c in rows]}


# =============================================================
# ADMIN — ASSIGN / LIST / STATS / REVIEW / PROPOSALS / REPORT
# =============================================================
@router.post("/admin/video-tasks", dependencies=[Depends(_admin_section_guard)])
def vt_assign(payload: dict = Body(...), db: Session = Depends(get_db), _=Depends(get_admin)):
    _seed_channels(db)
    tid = int(payload.get("teacher_id") or 0)
    title = (payload.get("title") or "").strip()
    dl = _parse_deadline(payload.get("deadline"))
    if not tid or not title:
        raise HTTPException(400, "Teacher and title are required")
    if not dl:
        raise HTTPException(400, "A valid deadline is required")
    tp = _teacher_profile(db, tid)
    if not tp:
        raise HTTPException(404, "Teacher not found")
    ch = None
    cid = payload.get("channel_id")
    if cid:
        ch = db.query(VideoChannel).filter(VideoChannel.id == int(cid)).first()
    # collab teachers (primary ke alawa additional) — inko bhi wahi task dikhega
    import json as _json_c
    _collab = []
    for x in (payload.get("collab_teacher_ids") or []):
        try:
            xi = int(x)
            if xi and xi != tid and xi not in _collab:
                _collab.append(xi)
        except Exception:
            pass
    try:
        t = VideoTask(
            teacher_id=tid, title=title,
            channel_id=ch.id if ch else None,
            channel_name=ch.name if ch else "",
            subject=(payload.get("subject") or "").strip(),
            video_type=(payload.get("video_type") or "").strip(),
            thumbnail_b64=_checked_b64(payload),
            thumbnail_link=(payload.get("thumbnail_link") or "").strip(),
            reference=(payload.get("reference") or "").strip(),
            remarks=(payload.get("remarks") or "").strip(),
            streaming=(payload.get("streaming") or "").strip(),
            deadline=dl, status="assigned", proposed_by="admin", proposal_ok="approved",
        )
        if _collab:
            try: t.collab_teacher_ids = _json_c.dumps(_collab)
            except Exception: pass   # column abhi models me na ho to bhi crash na ho
        db.add(t)
        _hist_add(t, "assigned", "Deadline: %s" % dl.strftime("%d %b %Y, %I:%M %p"))
        # primary + collab sabko notify
        _notify_ids = [tid] + _collab
        _collab_note = (" (collab with %d more)" % len(_collab)) if _collab else ""
        for _ntid in _notify_ids:
            _ntp = _teacher_profile(db, _ntid)
            if _ntp and _ntp.user_id:
                _vt_notify(db, _ntp.user_id, "🎬 New Video Task Assigned",
                           f'You have been assigned a new video task: "{title}"'
                           + (f' for {ch.name}' if ch else '')
                           + _collab_note
                           + f'. Deadline: {dl.strftime("%d %b %Y, %I:%M %p")}. '
                           f'Please check My Tasks for the thumbnail and details.')
        db.commit()
    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        msg = str(e)
        if "1406" in msg or "Data too long" in msg:
            raise HTTPException(400, "Thumbnail database ki limit se bada hai — "
                                     "drive link paste karke assign karein. (Ek baar backend "
                                     "restart karwein: column apne aap upgrade ho jayega.)")
        raise HTTPException(400, f"Could not assign the task: {e}")
    return {"ok": True, "id": t.id}


@router.post("/admin/video-tasks/{task_id}/mark-old", dependencies=[Depends(_admin_section_guard)])
def vt_mark_old(task_id: int, payload: dict = Body(default={}),
                db: Session = Depends(get_db), _=Depends(get_admin)):
    """Project ko OLD/NEW mark karo. Old = pre-portal/purana content -> is month ke
    performance me count NAHI hoga. New (default) -> count hoga."""
    t = db.query(VideoTask).filter(VideoTask.id == task_id).first()
    if not t:
        raise HTTPException(404, "Task not found")
    t.is_old = bool((payload or {}).get("is_old", True))
    db.commit()
    try:
        import perf_engine as _pe; _pe.bust_board_cache()
    except Exception:
        pass
    return {"ok": True, "id": t.id, "is_old": bool(t.is_old)}


@router.post("/admin/video-tasks/{task_id}/verify-complete", dependencies=[Depends(_admin_section_guard)])
def vt_verify_complete(task_id: int, payload: dict = Body(...),
                       db: Session = Depends(get_db), _=Depends(get_admin)):
    """Ek hi action se poore collab task ko verify: 'Task Completed' -> saare collab
    teachers verified + status Approved + SAB teachers ko notification (sirf submit karne
    wale ko nahi). 'Task Not Completed' -> reopen (reshoot) + sab ko notify."""
    import json as _j
    t = db.query(VideoTask).filter(VideoTask.id == task_id).first()
    if not t:
        raise HTTPException(404, "Task not found")
    completed = bool(payload.get("completed", True))
    remarks = (payload.get("remarks") or "").strip()
    allids = _collab_all_ids(t)
    # teacher profile id -> user id (notification bhejne ke liye)
    def _uid(pid):
        _tp = db.query(TeacherProfile).filter(TeacherProfile.id == pid).first()
        return _tp.user_id if _tp else None
    if completed:
        ncmap = _collab_ncmap(t)
        # 'not completed' mark kiye teachers ko verify NAHI karte — baaki sab verified.
        _ok_ids = [i for i in allids if not ncmap.get(str(i))]
        _nc_ids = [i for i in allids if ncmap.get(str(i))]
        vmap = {str(i): True for i in _ok_ids}
        t.collab_verified = _j.dumps(vmap)
        t.status = "approved"
        t.reviewed = True
        if remarks:
            t.review_remarks = remarks
        _hist_add(t, "approved", "Task verified by production manager — %d completed, %d not completed"
                  % (len(_ok_ids), len(_nc_ids)))
        for pid in _ok_ids:
            uid = _uid(pid)
            if uid:
                _vt_notify(db, uid, "\u2705 Task Verified & Completed",
                           'Your collaborative task "%s" has been verified by the production manager. '
                           'Task complete — great teamwork!' % t.title)
        for pid in _nc_ids:
            uid = _uid(pid)
            if uid:
                _vt_notify(db, uid, "Your part was not completed",
                           'On the collaborative task "%s", your part was marked NOT completed by the '
                           'production manager. The video was approved for the other teachers, but this '
                           'counts as not completed for you and affects your payout.' % t.title,
                           ntype="warning")
    else:
        reshoot = bool(payload.get("reshoot", False))
        t.collab_verified = "{}"
        t.reviewed = True
        if reshoot:
            # Admin ne RESHOOT diya — task dobara khulta hai, teacher resubmit kar sakta hai.
            t.status = "reshoot"
            t.review_remarks = remarks or "Not completed — reshoot allowed by production manager"
            _hist_add(t, "reshoot", "Not completed — reshoot allowed"
                      + (" — " + remarks if remarks else ""))
            for pid in allids:
                uid = _uid(pid)
                if uid:
                    _vt_notify(db, uid, "\U0001f501 Reshoot Allowed",
                               'Your collaborative task "%s" was not completed, but the production manager '
                               'has allowed a reshoot%s. Please record and submit again.'
                               % (t.title, (" (" + remarks + ")") if remarks else ""))
        else:
            # NO reshoot — task LOCK. Teacher tab tak resubmit nahi kar sakta jab tak admin
            # reshoot na de. Warning + not-completed-on-time +1 + payout DELAY (on_time=False).
            t.status = "not_completed"
            t.on_time = False
            t.review_remarks = remarks or "Marked NOT completed (locked) by production manager"
            _hist_add(t, "rejected", "Task NOT completed — LOCKED (no reshoot)"
                      + (" — " + remarks if remarks else ""))
            for pid in allids:
                uid = _uid(pid)
                if uid:
                    _vt_notify(db, uid, "Task Not Completed — Locked",
                               'Your collaborative task "%s" was marked NOT COMPLETED by the production manager%s. '
                               'This counts as not completed on time and affects your payout (delayed). '
                               'You cannot resubmit until the production manager allows a reshoot.'
                               % (t.title, (" (" + remarks + ")") if remarks else ""),
                               ntype="warning")
    db.commit()
    return {"ok": True, "completed": completed, "status": t.status,
            "collab_teachers": [{"id": i, "name": _teacher_name(db, i),
                                 "verified": bool(_collab_vmap(t).get(str(i)))} for i in allids]}


@router.post("/admin/video-tasks/{task_id}/verify-teacher", dependencies=[Depends(_admin_section_guard)])
def vt_verify_teacher(task_id: int, payload: dict = Body(...),
                      db: Session = Depends(get_db), _=Depends(get_admin)):
    """Production manager collab task me har teacher ko alag verify karta hai.
    Sab verify -> task 'Approved'. Jo teacher task me hi nahi uska verify -> error
    (Task not completed by them)."""
    t = db.query(VideoTask).filter(VideoTask.id == task_id).first()
    if not t:
        raise HTTPException(404, "Task not found")
    tid = int(payload.get("teacher_id") or 0)
    verified = payload.get("verified", True)
    allids = _collab_all_ids(t)
    if tid not in allids:
        raise HTTPException(400, "This teacher is not part of this task.")
    import json as _j
    vmap = _collab_vmap(t)
    if verified:
        vmap[str(tid)] = True
    else:
        vmap.pop(str(tid), None)
    t.collab_verified = _j.dumps(vmap)
    all_ok = bool(allids) and all(vmap.get(str(i)) for i in allids)
    _hist_add(t, "verify", "%s %s by production manager" % (
        _teacher_name(db, tid), "verified" if verified else "verification removed"))
    if all_ok:
        _hist_add(t, "approved", "All collab teachers verified — Approved")
    db.commit()
    return {"ok": True, "all_verified": all_ok,
            "collab_teachers": [{"id": i, "name": _teacher_name(db, i),
                                 "verified": bool(vmap.get(str(i)))} for i in allids]}


@router.post("/admin/video-tasks/{task_id}/edit-collab", dependencies=[Depends(_admin_section_guard)])
def vt_edit_collab(task_id: int, payload: dict = Body(...),
                   db: Session = Depends(get_db), _=Depends(get_admin)):
    """Add or remove collaborating teachers on an existing task (Admin).
    The primary teacher cannot be removed. Only edits the collaborator list and cleans
    per-teacher verify / not-completed flags — payout logic is untouched."""
    import json as _j
    t = db.query(VideoTask).filter(VideoTask.id == task_id).first()
    if not t:
        raise HTTPException(404, "Task not found")
    primary = t.teacher_id
    raw = payload.get("teacher_ids")
    if raw is None:
        raw = payload.get("collab_teacher_ids") or []
    new_ids = []
    for x in raw:
        try:
            xi = int(x)
        except Exception:
            continue
        if xi and xi != primary and xi not in new_ids:
            new_ids.append(xi)
    old_ids = _collab_extra_ids(t)
    added = [i for i in new_ids if i not in old_ids]
    removed = [i for i in old_ids if i not in new_ids]
    t.collab_teacher_ids = _j.dumps(new_ids)
    vmap = _collab_vmap(t); ncmap = _collab_ncmap(t)
    for rid in removed:
        vmap.pop(str(rid), None); ncmap.pop(str(rid), None)
    t.collab_verified = _j.dumps(vmap)
    t.collab_not_completed = _j.dumps(ncmap)
    for i in added:
        _hist_add(t, "collab_added", "%s added to collaboration by admin" % _teacher_name(db, i))
        _tp = db.query(TeacherProfile).filter(TeacherProfile.id == i).first()
        if _tp and _tp.user_id:
            _vt_notify(db, _tp.user_id, "Added to a collaboration",
                       'You have been added to the collaborative task "%s".' % (t.title or "a task"))
    for i in removed:
        _hist_add(t, "collab_removed", "%s removed from collaboration by admin" % _teacher_name(db, i))
        _tp = db.query(TeacherProfile).filter(TeacherProfile.id == i).first()
        if _tp and _tp.user_id:
            _vt_notify(db, _tp.user_id, "Removed from a collaboration",
                       'You are no longer part of the collaborative task "%s".' % (t.title or "a task"))
    db.commit()
    allids = _collab_all_ids(t)
    return {"ok": True, "added": len(added), "removed": len(removed),
            "collab_teachers": [{"id": i, "name": _teacher_name(db, i),
                                 "verified": bool(vmap.get(str(i))),
                                 "primary": (i == primary)} for i in allids]}


@router.get("/admin/collab-teachers", dependencies=[Depends(_admin_section_guard)])
def vt_collab_teachers(db: Session = Depends(get_db), _=Depends(get_admin)):
    """All active teachers (id + name) for the collaboration add/remove picker."""
    out = []
    for tp in db.query(TeacherProfile).join(User, TeacherProfile.user_id == User.id).filter(User.is_active == True).all():
        out.append({"id": tp.id, "name": (tp.user.name if tp.user else ("Teacher #%s" % tp.id))})
    out.sort(key=lambda x: x["name"].lower())
    return {"teachers": out}


@router.post("/admin/video-tasks/{task_id}/mark-collab-teacher", dependencies=[Depends(_admin_section_guard)])
def vt_mark_collab_teacher(task_id: int, payload: dict = Body(...),
                           db: Session = Depends(get_db), _=Depends(get_admin)):
    """Collab task me EK teacher ka state set karo: 'not_completed' / 'verified' / 'pending'.
    'not_completed' -> us teacher ne apna kaam nahi kiya; verify-all me wo verified nahi hoga
    aur uske payout par asar padega (baaki teachers verified ho jaate hain)."""
    import json as _j
    t = db.query(VideoTask).filter(VideoTask.id == task_id).first()
    if not t:
        raise HTTPException(404, "Task not found")
    tid = int(payload.get("teacher_id") or 0)
    state = (payload.get("state") or "").strip()
    allids = _collab_all_ids(t)
    if tid not in allids:
        raise HTTPException(400, "This teacher is not part of this task.")
    vmap = _collab_vmap(t)
    ncmap = _collab_ncmap(t)
    if state == "not_completed":
        ncmap[str(tid)] = True
        vmap.pop(str(tid), None)
        _hist_add(t, "verify", "%s marked NOT COMPLETED by production manager" % _teacher_name(db, tid))
        _tp = db.query(TeacherProfile).filter(TeacherProfile.id == tid).first()
        if _tp and _tp.user_id:
            _vt_notify(db, _tp.user_id, "Your part was not completed",
                       'On the collaborative task "%s", your part was marked NOT completed by the '
                       'production manager. This affects your payout.' % t.title, ntype="warning")
    elif state == "verified":
        vmap[str(tid)] = True
        ncmap.pop(str(tid), None)
        _hist_add(t, "verify", "%s verified by production manager" % _teacher_name(db, tid))
    else:  # pending -> reset
        vmap.pop(str(tid), None)
        ncmap.pop(str(tid), None)
        _hist_add(t, "verify", "%s reset to pending by production manager" % _teacher_name(db, tid))
    t.collab_verified = _j.dumps(vmap)
    t.collab_not_completed = _j.dumps(ncmap)
    db.commit()
    return {"ok": True,
            "collab_teachers": [{"id": i, "name": _teacher_name(db, i),
                                 "verified": bool(vmap.get(str(i))),
                                 "not_completed": bool(ncmap.get(str(i)))} for i in allids]}


_ADMIN_TASK_JOB_LOCK = Lock()
_ADMIN_TASK_RUNNING = set()


def _admin_task_job(job):
    """Run after the response on an independent, short-lived DB session."""
    from database import SessionLocal
    with _ADMIN_TASK_JOB_LOCK:
        if job in _ADMIN_TASK_RUNNING:
            return
        _ADMIN_TASK_RUNNING.add(job)
    try:
        with SessionLocal() as db:
            if job == "reminders":
                _vt_sweep_inner(db, admin=True)
                return
            from sqlalchemy.orm import defer
            teacher_ids = [tid for (tid,) in db.query(TeacherProfile.id)]
            for tid in teacher_ids:
                try:
                    tp = db.get(TeacherProfile, tid, options=[defer(TeacherProfile.photo_b64)])
                    if tp is not None:
                        _ensure_special_teacher(db, tp)
                except Exception:
                    db.rollback()
    except Exception:
        import logging
        logging.getLogger(__name__).exception("Admin task maintenance failed (%s)", job)
    finally:
        with _ADMIN_TASK_JOB_LOCK:
            _ADMIN_TASK_RUNNING.discard(job)


def _after_admin_read(background_tasks, job):
    global _VT_SWEEP_LAST
    if background_tasks is None:
        return
    now = time.time()
    with _ADMIN_TASK_JOB_LOCK:
        if job in _ADMIN_TASK_RUNNING:
            return
        if job == "reminders":
            if now - globals().get("_VT_SWEEP_LAST", 0) < 90:
                return
            _VT_SWEEP_LAST = now
        else:
            if now - _SPECIAL_ENSURE_TS[0] < 300:
                return
            _SPECIAL_ENSURE_TS[0] = now
        background_tasks.add_task(_admin_task_job, job)


def _admin_task_rows(q, *, summary=False, omit_media=False):
    """Fetch only fields used by _task_out. The thumbnail stays in the DB."""
    from sqlalchemy.orm import load_only
    fields = """id title teacher_id channel_id channel_name video_type thumbnail_link
        reference remarks proposal_slide proposal_slide_name proposal_refs proposal_slides
        proposal_media_note reference_video deadline status proposed_by proposal_ok is_old
        submitted_link submitted_at edited_link lifecycle on_time reviewed review_remarks
        reject_count no_resubmit kind subject weekly_quota weekly_day item_source streaming
        youtube_url yt_video_id upload_date upload_remarks yt_views yt_views_at created_at
        updated_at collab_teacher_ids collab_verified collab_not_completed submitted_by
        thumbnail_required editor_id graphics_id collab_editor_ids admin_seen_at last_link_at
        project_editor_id""".split()
    if omit_media:
        fields = [k for k in fields if k not in ("proposal_slide","proposal_slide_name","proposal_refs","proposal_slides")]
    if not summary:
        fields.append("status_history")
    return q.options(load_only(*(getattr(VideoTask, k) for k in fields))).add_columns(
        (func.length(VideoTask.thumbnail_b64) > 0).label("has_thumb")).all()


@router.get("/admin/video-tasks", dependencies=[Depends(_admin_section_guard)])
def vt_admin_list(teacher_id: int = 0, status: str = "", channel_id: int = 0,
                  video_type: str = "",
                  db: Session = Depends(get_db), _=Depends(get_admin),
                  background_tasks: BackgroundTasks = None):
    _after_admin_read(background_tasks, "reminders")
    q = db.query(VideoTask).filter(VideoTask.proposal_ok != "pending", NOT_SPECIAL, NOT_YOUTUBER,
                                   VideoTask.cancelled.isnot(True))
    if teacher_id:
        q = q.filter(VideoTask.teacher_id == teacher_id)
    if status:
        q = q.filter(VideoTask.status == status)
    if channel_id:
        q = q.filter(VideoTask.channel_id == channel_id)
    if video_type:
        q = q.filter(VideoTask.video_type == video_type)
    tasks = _admin_task_rows(q.order_by(VideoTask.created_at.desc()))
    props = _admin_task_rows(db.query(VideoTask).filter(
        VideoTask.proposal_ok == "pending", NOT_YOUTUBER, VideoTask.cancelled.isnot(True)
    ).order_by(VideoTask.created_at.desc()))
    urgent = _admin_task_rows(db.query(VideoTask).filter(
        VideoTask.kind == "urgent", NOT_YOUTUBER, VideoTask.cancelled.isnot(True)
    ).order_by(VideoTask.created_at.desc()))
    _tnm = _all_teacher_names(db)
    _allids = [t.id for group in (tasks, props, urgent) for t, _ in group]
    _ts = {t.id for group in (tasks, props, urgent) for t, has in group if has}
    # N+1 KILLER: comment-count, editor/graphics naam, graphics-task, aur status-history —
    # sab ek-ek batched query me (pehle har task ke liye alag -> 30-45s; ab turant).
    _cc, _sm, _gm, _em = _vt_batch_maps(db, _allids)
    _mk = lambda t: _task_out(db, t, tname_map=_tnm, thumb_set=_ts,
                              cc_map=_cc, staff_map=_sm, gt_map=_gm, ev_map=_em)
    return {"tasks": [_mk(t) for t, _ in tasks],
            "proposals": [_mk(t) for t, _ in props],
            "urgent": [_mk(t) for t, _ in urgent]}


@router.get("/admin/video-tasks/badge", dependencies=[Depends(_admin_section_guard)])
def vt_admin_badge(db: Session = Depends(get_db), _=Depends(get_admin)):
    """v115: halka sidebar badge count — Task Manager page khole bina bhi naya
    proposal ya review-pending submission ka indicator dikhe (dashboard load +
    notification poll pe refresh hota hai)."""
    from sqlalchemy import and_, case
    def count_if(*rules):
        return func.count(case((and_(*rules), 1)))
    checking, proposals, urgent = db.query(
        count_if(VideoTask.proposal_ok != "pending", NOT_SPECIAL,
                 VideoTask.status == "submitted", VideoTask.reviewed.isnot(True)),
        count_if(VideoTask.proposal_ok == "pending"),
        count_if(VideoTask.kind == "urgent", VideoTask.status != "uploaded")
    ).filter(NOT_YOUTUBER, VideoTask.cancelled.isnot(True)).one()
    return {"checking": checking, "proposals": proposals,
            "urgent": urgent,
            "count": checking + proposals}


@router.get("/admin/video-tasks/stats", dependencies=[Depends(_admin_section_guard)])
def vt_admin_stats(db: Session = Depends(get_db), _=Depends(get_admin),
                   background_tasks: BackgroundTasks = None):
    _after_admin_read(background_tasks, "reminders")
    tasks = (db.query(VideoTask.id, VideoTask.teacher_id, VideoTask.collab_teacher_ids,
                      VideoTask.status, VideoTask.deadline, VideoTask.submitted_at,
                      VideoTask.on_time, VideoTask.video_type)
             .filter(VideoTask.proposal_ok != "pending", NOT_SPECIAL, NOT_YOUTUBER,
                     VideoTask.cancelled.isnot(True)).all())
    now = _now_ist()
    total = len(tasks)
    # Exclusive lifecycle buckets — done + approval_pending + pending == total (hamesha)
    done = sum(1 for t in tasks if (t.status or "") in VT_COMPLETED_STATUSES)
    approval_pending = sum(1 for t in tasks if (t.status or "") == "submitted")
    pending = total - done - approval_pending
    # Delayed = cross-cutting overlay (kisi bhi open ya late-submitted task par lag sakta hai)
    delayed = sum(1 for t in tasks
                  if (_live_on_time(t) is False) or
                  ((t.status or "") in VT_OPEN_STATUSES and t.deadline and t.deadline < now))
    ranks = _admin_task_ranks(db, tasks)
    top = ranks[0] if ranks else None
    most_delayed = None
    if ranks:
        md = max(ranks, key=lambda r: r["delayed"])
        if md["delayed"] > 0:
            most_delayed = md
    proposals = db.query(func.count(VideoTask.id)).filter(VideoTask.proposal_ok == "pending", NOT_YOUTUBER, VideoTask.cancelled.isnot(True)).scalar()
    by_type = {}
    for t in tasks:
        k = (getattr(t, "video_type", "") or "").strip() or "Uncategorized"
        by_type[k] = by_type.get(k, 0) + 1
    return {"total": total, "done": done, "approval_pending": approval_pending,
            "pending": pending, "delayed": delayed,
            "proposals": proposals, "by_teacher": ranks, "by_type": by_type,
            "top": top, "most_delayed": most_delayed}


@router.post("/admin/video-tasks/{task_id}/review", dependencies=[Depends(_admin_section_guard)])
def vt_review(task_id: int, payload: dict = Body(...),
              db: Session = Depends(get_db), _=Depends(get_admin)):
    t = db.query(VideoTask).filter(VideoTask.id == task_id).first()
    if not t:
        raise HTTPException(404, "Task not found")
    action = (payload.get("action") or "").strip().lower()
    if action not in REVIEW_ACTIONS:
        raise HTTPException(400, "Invalid review action")
    remarks = (payload.get("remarks") or "").strip()
    tp = _teacher_profile(db, t.teacher_id)
    uid = tp.user_id if tp else None

    if action in ("rejected", "reshoot"):
        final = bool(payload.get("final") or payload.get("no_resubmit"))
        ndl = _parse_deadline(payload.get("new_deadline"))
        if not final and not ndl:
            raise HTTPException(400, "Set a new deadline, or choose Final reject (no re-submission)")
        t.status = action            # "reshoot" / "rejected" — filter me track hota hai
        t.reject_count = (t.reject_count or 0) + 1
        t.reviewed = True
        t.review_remarks = remarks
        t.submitted_link = ""
        t.submitted_at = None
        t.on_time = None
        t.warned_24h = False
        t.warned_overdue = False
        t.no_resubmit = final
        _word = "Reshoot" if action == "reshoot" else "Rejected"
        if final:
            # final: no re-submission — only remarks are shown to the creator
            _hist_add(t, action, ("%s — final, no re-submission" % _word)
                      + (f": {remarks}" if remarks else ""))
            if uid:
                _vt_notify(db, uid, f"Video Task {_word} — no re-submission",
                           f'Your submission for "{t.title}" was {_word.lower()}.'
                           + (f' Remarks: {remarks}' if remarks else '')
                           + ' No re-submission is required.',
                           link=str(t.id))
        else:
            t.deadline = ndl
            _hist_add(t, action, ("%s — sent back for re-submission" % _word)
                      + (f": {remarks}" if remarks else "")
                      + " — new deadline: " + ndl.strftime("%d %b %Y, %I:%M %p"))
            if uid:
                _vt_notify(db, uid, f"Video Task Sent Back — {_word}",
                           f'Your submission for "{t.title}" needs a {_word.lower()}'
                           + (f': {remarks}' if remarks else '.')
                           + f' New deadline: {ndl.strftime("%d %b %Y, %I:%M %p")}. '
                           f'Please submit again from My Tasks.',
                           link=str(t.id))
    else:
        t.status = action
        t.reviewed = True
        t.review_remarks = remarks
        # Urgent video: on-time = teacher ki di hui deadline tak UPLOAD hua ya nahi
        if action == "uploaded" and (getattr(t, "kind", "") or "") == "urgent" and t.deadline:
            t.on_time = (_now_ist() <= t.deadline)
        # Normal video approve/etc: on_time ko current deadline se refresh rakho — agar admin ne
        # submission ke baad deadline aage kar di thi to stored 'delayed' bhi hat jaaye.
        elif getattr(t, "submitted_at", None) and t.deadline:
            t.on_time = bool(t.submitted_at <= t.deadline)
        label = {"approved": "Approved", "editing_soon": "Editing Soon",
                 "editing_done": "Editing Done", "uploaded": "Uploaded"}[action]
        _hist_add(t, action, remarks)
        if uid:
            _vt_notify(db, uid, f"✅ Video Task Update — {label}",
                       f'Your video "{t.title}" status is now: {label}'
                       + (f'. Remarks: {remarks}' if remarks else '.'))
    # Production bridge: legacy Task Manager me liya gaya review action production lifecycle me
    # sync karo, taaki PM portal aur admin dono ek jaisa dikhein. (Warna approve hone par bhi
    # video PM Review me atki reh jaati thi.) Sirf production-tracked tasks (lifecycle set) ke liye.
    try:
        if getattr(t, "lifecycle", ""):
            _lc = None
            if action == "approved":
                _lc = "approved"
            elif action == "editing_soon":
                _lc = "editing"
            elif action == "editing_done":
                _lc = "editing_done"
            elif action == "uploaded":
                _lc = "uploaded"
            elif action == "reshoot":
                _lc = "reshoot_required"
            elif action == "rejected":
                _final = bool(payload.get("final") or payload.get("no_resubmit"))
                _lc = "rejected" if _final else "changes_required"
            if _lc and _lc != (t.lifecycle or ""):
                import production_core as _pc
                _pc.set_state(db, t, _lc, actor=_, event="legacy_review_" + action, force=True)
    except Exception:
        pass
    db.commit()
    return {"ok": True, "status": t.status}


@router.post("/admin/video-tasks/{task_id}/approve-proposal", dependencies=[Depends(_admin_section_guard)])
def vt_approve_proposal(task_id: int, payload: dict = Body(...),
                        db: Session = Depends(get_db), _=Depends(get_admin)):
    t = db.query(VideoTask).filter(VideoTask.id == task_id,
                                   VideoTask.proposal_ok == "pending").first()
    if not t:
        raise HTTPException(404, "Proposal not found")
    dl = _parse_deadline(payload.get("deadline"))
    if not dl:
        raise HTTPException(400, "A valid deadline is required")
    ch = None
    cid = payload.get("channel_id")
    if cid:
        ch = db.query(VideoChannel).filter(VideoChannel.id == int(cid)).first()
    try:
        b64 = _checked_b64(payload)
        if b64:
            t.thumbnail_b64 = __import__("r2_storage").normalize(b64, "thumbnails", "image/jpeg")
        if payload.get("thumbnail_link"):
            t.thumbnail_link = payload["thumbnail_link"].strip()
        if payload.get("reference"):
            t.reference = payload["reference"].strip()
        if payload.get("remarks"):
            t.remarks = payload["remarks"].strip()
        if payload.get("video_type") is not None:
            t.video_type = (payload.get("video_type") or "").strip()
        if (payload.get("subject") or "").strip():
            t.subject = payload["subject"].strip()   # admin ne approval par subject chuna to override, warna proposal ka subject rahe
        # collab carry-forward: agar payload me teachers aaye to set karo, warna proposal
        # par jo the wahi rahein (admin ko dobara select na karna pade).
        import json as _json_ap
        _ap_collab = []
        for x in (payload.get("collab_teacher_ids") or []):
            try:
                xi = int(x)
            except Exception:
                continue
            if xi and xi != t.teacher_id and xi not in _ap_collab:
                _ap_collab.append(xi)
        if _ap_collab:
            try: t.collab_teacher_ids = _json_ap.dumps(_ap_collab)
            except Exception: pass
        if ch:
            t.channel_id = ch.id
            t.channel_name = ch.name
        t.deadline = dl
        t.status = "assigned"
        t.proposal_ok = "approved"
        _hist_add(t, "assigned", "Proposal approved — deadline: " + dl.strftime("%d %b %Y, %I:%M %p"))
        tp = _teacher_profile(db, t.teacher_id)
        if tp and tp.user_id:
            _vt_notify(db, tp.user_id, "✅ Video Proposal Approved",
                       f'Your video proposal "{t.title}" has been approved. '
                       f'Deadline: {dl.strftime("%d %b %Y, %I:%M %p")}. '
                       f'Thumbnail and details are available in My Tasks.')
        # collab teachers ko bhi batao — unke My Tasks me ye video aa jaayega
        try:
            _ap_ids = _json_ap.loads(t.collab_teacher_ids) if getattr(t, "collab_teacher_ids", "") else []
        except Exception:
            _ap_ids = []
        for _cid in _ap_ids:
            _ctp = _teacher_profile(db, _cid)
            if _ctp and _ctp.user_id and _ctp.user_id != (tp.user_id if tp else None):
                _vt_notify(db, _ctp.user_id, "🎬 Collab Video Task",
                           f'You are a collaborator on the approved video "{t.title}". '
                           f'Deadline: {dl.strftime("%d %b %Y, %I:%M %p")}. Check My Tasks.')
        db.commit()
    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        raise HTTPException(400, f"Could not approve the proposal: {e}")
    return {"ok": True, "id": t.id}


@router.post("/admin/video-tasks/{task_id}/reject-proposal", dependencies=[Depends(_admin_section_guard)])
def vt_reject_proposal(task_id: int, payload: dict = Body(default={}),
                       db: Session = Depends(get_db), _=Depends(get_admin)):
    t = db.query(VideoTask).filter(VideoTask.id == task_id,
                                   VideoTask.proposal_ok == "pending").first()
    if not t:
        raise HTTPException(404, "Proposal not found")
    t.proposal_ok = "rejected"
    t.status = "rejected"
    t.reviewed = True
    t.review_remarks = (payload.get("remarks") or "").strip()
    _hist_add(t, "rejected", "Proposal not approved" + (f": {t.review_remarks}" if t.review_remarks else ""))
    tp = _teacher_profile(db, t.teacher_id)
    if tp and tp.user_id:
        _vt_notify(db, tp.user_id, "❌ Video Proposal Not Approved",
                   f'Your video proposal "{t.title}" was not approved'
                   + (f': {t.review_remarks}' if t.review_remarks else '.'))
    db.commit()
    return {"ok": True}


@router.post("/admin/video-tasks/{task_id}/notify-students", dependencies=[Depends(_admin_section_guard)])
def vt_notify_students(task_id: int, payload: dict = Body(default={}),
                       db: Session = Depends(get_db), _=Depends(get_admin)):
    """Video link students ko notification se — click pe link open hota hai."""
    t = db.query(VideoTask).filter(VideoTask.id == task_id).first()
    if not t:
        raise HTTPException(404, "Task not found")
    link = (payload.get("link") or t.submitted_link or "").strip()
    if not link:
        raise HTTPException(400, "No video link attached to this task yet")
    msg = (payload.get("message") or "").strip() or \
        f'A new video "{t.title}" is now available' + \
        (f' on {t.channel_name}' if t.channel_name else '') + '. Tap to watch.'
    users = db.query(User).filter(User.is_active == True, User.role == "student").all()
    for u in users:
        _vt_notify(db, u.id, f"🎬 New Video: {t.title}", msg, "video_link", link)
    db.commit()
    return {"ok": True, "count": len(users)}


@router.post("/admin/video-tasks/{task_id}/edit", dependencies=[Depends(_admin_section_guard)])
def vt_edit(task_id: int, payload: dict = Body(...),
            db: Session = Depends(get_db), _=Depends(get_admin)):
    """Assign hone ke baad bhi task ke details badal sakte ho — title, channel,
    type, deadline, reference, remarks, thumbnail. Change history me note jata hai."""
    t = db.query(VideoTask).filter(VideoTask.id == task_id).first()
    if not t:
        raise HTTPException(404, "Task not found")
    changes = []
    title = (payload.get("title") or "").strip()
    if title and title != t.title:
        changes.append("title")
        t.title = title
    if payload.get("deadline") is not None:
        ndl = _parse_deadline(payload.get("deadline"))
        if not ndl:
            raise HTTPException(400, "A valid deadline is required")
        if ndl != t.deadline:
            changes.append("deadline → " + ndl.strftime("%d %b %Y, %I:%M %p"))
            t.deadline = ndl
            t.warned_24h = False
            t.warned_overdue = False
        # submission ke baad on_time HAMESHA current deadline se refresh — chahe deadline same ho
        # ya badli ho. PM portal (recompute_on_time) bhi aise hi karta hai; isse admin se deadline
        # aage karte hi 'delayed' apne aap hat jaata hai (pehle sirf change hone par hota tha).
        if getattr(t, "submitted_at", None) and t.deadline:
            _new_ot = bool(t.submitted_at <= t.deadline)
            if _new_ot != t.on_time:
                t.on_time = _new_ot
                if "on-time status refreshed" not in changes and not any(c.startswith("deadline") for c in changes):
                    changes.append("on-time status refreshed")
    if payload.get("video_type") is not None:
        vt2 = (payload.get("video_type") or "").strip()
        if vt2 != (t.video_type or ""):
            changes.append("type")
            t.video_type = vt2
    if payload.get("streaming") is not None:
        st2 = (payload.get("streaming") or "").strip()
        if st2 != (getattr(t, "streaming", "") or ""):
            changes.append("streaming")
            t.streaming = st2
    if payload.get("channel_id") is not None:
        ch = None
        cid = payload.get("channel_id")
        if cid:
            ch = db.query(VideoChannel).filter(VideoChannel.id == int(cid)).first()
            if not ch:
                raise HTTPException(404, "Channel not found")
        nid = ch.id if ch else None
        if nid != t.channel_id:
            changes.append("channel")
            t.channel_id = nid
            t.channel_name = ch.name if ch else ""
    if (getattr(t, "kind", "") or "") in ("one_shot", "rapid_revision", "project"):
        if payload.get("weekly_quota") is not None:
            try:
                wq = max(0, min(50, int(payload.get("weekly_quota") or 0)))
            except Exception:
                wq = 0
            if wq != (getattr(t, "weekly_quota", 0) or 0):
                changes.append("weekly target → %d videos/week" % wq if wq else "weekly target hataya")
                t.weekly_quota = wq
        if payload.get("weekly_day") is not None:
            wd = (payload.get("weekly_day") or "").strip().lower()
            if wd and wd not in WEEK_DAYS:
                raise HTTPException(400, "Weekly day invalid — monday..sunday")
            if wd != (getattr(t, "weekly_day", "") or ""):
                changes.append("weekly deadline day → " + (wd.title() if wd else "—"))
                t.weekly_day = wd
        # v92: chapters bhi edit — admin checklist se select kare kaunse chapters
        # task me rahen (TMA hatana ho ya koi wapas add karna ho). Link wali row
        # remove ho to wo bhi allow (admin ka conscious choice) — history me note.
        sel = payload.get("chapters")
        if sel is not None:
            if not isinstance(sel, list):
                raise HTTPException(400, "chapters must be a list of titles")
            keep, seen_k = [], set()
            for x in sel:
                s2 = re.sub(r"\s+", " ", str(x or "")).strip()[:300]
                if s2 and s2.lower() not in seen_k:
                    seen_k.add(s2.lower())
                    keep.append(s2)
            if not keep:
                raise HTTPException(400, "At least one chapter must stay selected")
            excl = _excludes_get(t)
            rows = (db.query(VideoTaskChapter)
                    .filter(VideoTaskChapter.task_id == t.id).all())
            removed = 0
            for crow in rows:
                if _norm_ch(crow.title) not in seen_k:
                    excl.add(_norm_ch(crow.title))   # remember removal — auto-sync must NOT re-add it
                    db.delete(crow)
                    removed += 1
            existing = { _norm_ch(crow.title) for crow in rows
                        if _norm_ch(crow.title) in seen_k }
            sort = max([getattr(crow, "sort", 0) or 0 for crow in rows] + [-1]) + 1
            added = 0
            for s2 in keep:
                if _norm_ch(s2) not in existing:
                    db.add(VideoTaskChapter(task_id=t.id, title=s2, sort=sort))
                    sort += 1
                    added += 1
                excl.discard(_norm_ch(s2))   # kept / re-added -> no longer excluded
            _excludes_save(t, excl)
            if removed or added:
                changes.append("chapters (%d added, %d removed)" % (added, removed))
    for fld, col in (("reference", "reference"), ("reference_video", "reference_video"), ("remarks", "remarks")):
        if payload.get(fld) is not None:
            v = (payload.get(fld) or "").strip()
            if v != (getattr(t, col) or ""):
                changes.append(fld)
                setattr(t, col, v)
    try:
        b64 = _checked_b64(payload)
        if b64:
            t.thumbnail_b64 = __import__("r2_storage").normalize(b64, "thumbnails", "image/jpeg")
            changes.append("thumbnail")
    except HTTPException:
        raise
    if payload.get("thumbnail_link") is not None and (payload.get("thumbnail_link") or "").strip():
        t.thumbnail_link = payload["thumbnail_link"].strip()
        if "thumbnail" not in changes:
            changes.append("thumbnail")
    if not changes:
        return {"ok": True, "changed": []}
    _hist_add(t, "edited", "Updated: " + ", ".join(changes))
    tp = _teacher_profile(db, t.teacher_id)
    if tp and tp.user_id:
        _vt_notify(db, tp.user_id, "✏️ Video Task Updated",
                   f'Your video task "{t.title}" was updated ({", ".join(changes)}). '
                   f'Deadline: {t.deadline.strftime("%d %b %Y, %I:%M %p") if t.deadline else "—"}. '
                   f'Check My Tasks for details.')
    db.commit()
    return {"ok": True, "changed": changes}


def _purge_feedback_and_briefs(db, task_id=None, chapter_ids=None):
    """Delete TeacherRecordingFeedback + CreativeEditingBrief rows that FK-reference a video_task OR
    any of the given chapters — BEFORE that task/those chapters are deleted. Without this, MySQL
    rejects the parent delete with error 1451 (foreign key constraint fails). Table/row absence is
    tolerated. This is the single source of truth for cleaning up these two work-item tables."""
    chapter_ids = [c for c in (chapter_ids or []) if c]
    try:
        from models import TeacherRecordingFeedback as _RF, CreativeEditingBrief as _CB
    except Exception:
        return
    for _M in (_RF, _CB):
        conds = []
        if task_id:
            conds.append(_M.video_task_id == task_id)
        if chapter_ids:
            conds.append(_M.chapter_id.in_(chapter_ids))
        if not conds:
            continue
        try:
            db.query(_M).filter(or_(*conds)).delete(synchronize_session=False)
        except Exception:
            pass


def _purge_task_children(db, task_id):
    """Delete every child row that references a video_task via FK, so deleting the task
    does not hit a foreign-key constraint (MySQL error 1451). Safe if a table/row is absent."""
    # Collect this task's chapter ids FIRST — recording-feedback / creative-brief rows FK the chapters
    # too, so they must go before the chapters are deleted (else the chapter delete hits 1451).
    try:
        _chap_ids = [row[0] for row in db.query(VideoTaskChapter.id)
                     .filter(VideoTaskChapter.task_id == task_id).all()]
    except Exception:
        _chap_ids = []
    _purge_feedback_and_briefs(db, task_id=task_id, chapter_ids=_chap_ids)
    try:
        db.query(VideoTaskChapter).filter(VideoTaskChapter.task_id == task_id).delete(synchronize_session=False)
    except Exception:
        pass
    try:
        db.query(VideoTaskComment).filter(VideoTaskComment.task_id == task_id).delete(synchronize_session=False)
    except Exception:
        pass
    try:
        from models import VideoViewSnapshot as _VVS
        db.query(_VVS).filter(_VVS.task_id == task_id).delete(synchronize_session=False)
    except Exception:
        pass
    # Production management tables also FK to video_tasks.id
    try:
        from models import (EditingSession as _ES, GraphicsTask as _GT, TaskReview as _TR,
                             ProductionEvent as _PE, TaskAttachment as _TA)
        for _M in (_ES, _GT, _TR, _PE, _TA):
            try:
                db.query(_M).filter(_M.task_id == task_id).delete(synchronize_session=False)
            except Exception:
                pass
    except Exception:
        pass


@router.delete("/admin/video-tasks/{task_id}", dependencies=[Depends(_admin_section_guard)])
def vt_delete(task_id: int, db: Session = Depends(get_db), _=Depends(get_admin)):
    """v97: assigned video task delete — chapter rows bhi saath clean. Permanent action.
    Teacher ko notification jati hai taaki My Tasks se gayab hone pe confusion na ho."""
    t = db.query(VideoTask).filter(VideoTask.id == task_id).first()
    if not t:
        raise HTTPException(404, "Task not found")
    title = t.title or "Video task"
    tp = _teacher_profile(db, t.teacher_id)
    # Special (auto-provisioned) projects — One Shot / Rapid Revision / project —
    # are re-created by _ensure_special_teacher on every load. A hard delete would
    # therefore reappear on the next refresh. Soft-delete (cancelled) so it stays
    # gone: the existence check still finds this row (so it is NOT recreated) and
    # _special_payload hides cancelled rows from both admin and teacher.
    if (t.kind or "normal") in ("one_shot", "rapid_revision", "project"):
        t.cancelled = True
        try:
            _hist_add(t, "deleted", "Project removed by admin")
        except Exception:
            pass
        if tp and tp.user_id:
            _vt_notify(db, tp.user_id, "🗑️ Video Task Removed",
                       f'Your video task "{title}" was removed by the admin. '
                       f'It no longer appears in My Tasks.')
        db.commit()
        return {"ok": True, "message": "Project deleted"}
    _purge_task_children(db, t.id)
    db.delete(t)
    if tp and tp.user_id:
        _vt_notify(db, tp.user_id, "🗑️ Video Task Removed",
                   f'Your video task "{title}" was removed by the admin. '
                   f'It no longer appears in My Tasks.')
    db.commit()
    return {"ok": True, "message": "Task deleted"}


@router.get("/admin/video-tasks/{task_id}/chapters", dependencies=[Depends(_admin_section_guard)])
def vt_task_chapter_options(task_id: int,
                            db: Session = Depends(get_db), _=Depends(get_admin)):
    """Edit modal ki chapter-checklist: subject ka poora syllabus master (PE/TMA tag
    ke saath) + current task chapters pre-checked. Custom titles (master me na hon)
    bhi dikhte hain — warna admin save karte hi wo silently remove ho jaate."""
    t = db.query(VideoTask).filter(VideoTask.id == task_id).first()
    if not t:
        raise HTTPException(404, "Task not found")
    rows = (db.query(VideoTaskChapter)
            .filter(VideoTaskChapter.task_id == t.id)
            .order_by(VideoTaskChapter.sort.asc(), VideoTaskChapter.id.asc()).all())
    current = [c.title for c in rows]
    curset = {x.strip().lower() for x in current}
    avail, source = [], ""
    base, cls = _display_base_cls(t.subject)
    if base:
        avail, source = _tagged_chapters_for(db, base, cls)
    items = [{"title": a["title"], "kind": a["kind"],
              "sel": a["title"].strip().lower() in curset} for a in avail]
    have = {a["title"].strip().lower() for a in avail}
    for cti in current:
        if cti.strip().lower() not in have:
            items.append({"title": cti, "kind": "", "sel": True})
    return {"items": items, "source": source, "total": len(current)}


def _subject_teachers(db, subject, class_level=""):
    """Subject (+optional class '10'/'12') ke ACTIVE teachers — auto-fetch."""
    from subjects_registry import squash
    sq = squash(subject)
    out = []
    if not sq:
        return out
    lv_want = class_level if class_level in ("10", "12") else ""
    for tp in db.query(TeacherProfile).all():
        _u = db.query(User).filter(User.id == tp.user_id).first()
        if _u is not None and _u.is_active is False:
            continue
        for nm, cl in _teacher_subject_list(db, tp):
            if squash(nm) != sq:
                continue
            lv = _class_level(cl)
            if lv_want and lv and lv != lv_want:
                continue
            out.append({"profile_id": tp.id,
                        "name": (_u.name if _u else "") or ("Teacher #%d" % tp.id),
                        "class": cl, "level": lv})
    # College / UG-PG subjects — Category Access se assigned teacher bhi auto-fetch ho
    # (ye subjects NIOS subject_classes me nahi hote). Sirf read/match — koi task nahi banta.
    if not lv_want:
        try:
            from category_models import Category, CategorySubject, TeacherCategorySubject
            noncat_ids = [c.id for c in db.query(Category).filter(
                Category.internal_key != "nios").all()]
            if noncat_ids:
                cs_ids = [cs.id for cs in db.query(CategorySubject).filter(
                    CategorySubject.category_id.in_(noncat_ids)).all()
                    if squash(cs.name or "") == sq]
                if cs_ids:
                    seen_pid = {o["profile_id"] for o in out}
                    for tcs in db.query(TeacherCategorySubject).filter(
                            TeacherCategorySubject.category_subject_id.in_(cs_ids)).all():
                        pid = tcs.teacher_id
                        if pid in seen_pid:
                            continue
                        tp = db.query(TeacherProfile).filter(TeacherProfile.id == pid).first()
                        if not tp:
                            continue
                        _u = db.query(User).filter(User.id == tp.user_id).first()
                        if _u is not None and _u.is_active is False:
                            continue
                        out.append({"profile_id": pid,
                                    "name": (_u.name if _u else "") or ("Teacher #%d" % pid),
                                    "class": "UG-PG", "level": ""})
                        seen_pid.add(pid)
        except Exception:
            pass
    return out


@router.get("/admin/video-tasks/subject-teachers", dependencies=[Depends(_admin_section_guard)])
def vt_subject_teachers(subject: str = "", class_level: str = "",
                        db: Session = Depends(get_db), _=Depends(get_admin)):
    """Project assign form — subject chunte hi teacher auto-fetch."""
    return {"teachers": _subject_teachers(db, subject, class_level)}


@router.post("/admin/video-tasks/project", dependencies=[Depends(_admin_section_guard)])
def vt_create_project(payload: dict = Body(...),
                      db: Session = Depends(get_db), _=Depends(get_admin)):
    """Multi-video PROJECT assign karo — weekly quota/day + FINAL deadline ke saath.
    Items: syllabus chapters se (connect=true) YA custom naam list (connect=false —
    timetable/chapters/parts se juda nahi). Teacher: manual ya subject se auto."""
    subject = (payload.get("subject") or "").strip()
    class_level = (payload.get("class_level") or "").strip()
    if class_level not in ("10", "12"):
        class_level = ""
    connect = bool(payload.get("connect"))
    # BULLETPROOF class: agar class explicitly nahi aayi to TITLE/SUBJECT se infer karo
    # ("Home Science 10" -> "10"). Warna syllabus-connect galti se Class 12 ke chapters utha leta tha.
    if not class_level:
        class_level = _class_level(payload.get("title") or "") or _class_level(subject) or ""
    # Syllabus se chapters chahiye par class ab bhi pata nahi -> galat class guess mat karo: saaf error.
    if connect and subject and class_level not in ("10", "12"):
        raise HTTPException(400, "Is subject ki class chuno (10 ya 12) — tabhi us class ke sahi "
                                 "syllabus chapters aayenge (10th aur 12th ke chapters alag hote hain).")
    final_dl = _parse_deadline(payload.get("deadline"))
    if not final_dl:
        raise HTTPException(400, "Final deadline is required")
    # teacher — manual dropdown ya subject se auto
    tp = None
    tid = int(payload.get("teacher_id") or 0)
    if tid:
        tp = _teacher_profile(db, tid)
        if not tp:
            raise HTTPException(404, "Teacher not found")
    elif subject:
        matches = _subject_teachers(db, subject, class_level)
        if not matches:
            raise HTTPException(400, "No active teacher found for this subject — "
                                     "please select one manually.")
        tp = _teacher_profile(db, matches[0]["profile_id"])
    if not tp:
        raise HTTPException(400, "Select a teacher, or choose a subject for auto-fetch.")
    display = _stable_subject_display(subject, class_level) if subject else ""
    title = (payload.get("title") or "").strip()
    if not title:
        title = "Project — %s" % display if display else ""
    if not title:
        raise HTTPException(400, "A subject or a project title is required")
    try:
        weekly_quota = max(0, min(50, int(payload.get("weekly_quota") or 0)))
    except Exception:
        weekly_quota = 0
    weekly_day = (payload.get("weekly_day") or "").strip().lower()
    if weekly_day and weekly_day not in WEEK_DAYS:
        raise HTTPException(400, "Invalid weekly day — use monday..sunday")
    # items — syllabus chapters (connect) ya custom list
    # chapter_scope: 'pe' = sirf Public Exam chapters (teacher ko TMA shoot nahi
    # karne), 'tma' = sirf TMA, '' / 'all' = PE+TMA dono
    chapter_scope = (payload.get("chapter_scope") or "").strip().lower()
    if chapter_scope not in ("pe", "tma"):
        chapter_scope = ""
    chapter_group = (payload.get("chapter_group") or "").strip().lower()
    if chapter_group not in ("chapters", "categories"):
        chapter_group = ""
    item_source, items = "custom", []
    if connect and subject:
        items, _src = _chapters_for(db, tp.id, subject, class_level, chapter_scope, chapter_group)
        item_source = "syllabus"
        if _src == "ambiguous":
            raise HTTPException(400, "Ye subject Class 10 aur 12 dono me hai — pehle class (10 ya 12) "
                                     "chuno taaki sahi class ke chapters aayein.")
        if not items:
            raise HTTPException(400, "No chapters found for this scope in the syllabus "
                                     "manager — choose a different chapter scope or enter "
                                     "video names manually (Connect: No).")
    else:
        seen_it = set()
        for it in (payload.get("items") or []):
            s2 = re.sub(r"\s+", " ", str(it or "")).strip()
            if s2 and s2.lower() not in seen_it:
                seen_it.add(s2.lower())
                items.append(s2[:300])
            if len(items) >= 100:
                break
        if not items:
            raise HTTPException(400, "Add at least 1 video/item name "
                                     "(or turn on syllabus connect).")
    import json as _json_cp
    _collab_p = []
    for x in (payload.get("collab_teacher_ids") or []):
        try:
            xi = int(x)
            if xi and xi != tp.id and xi not in _collab_p:
                _collab_p.append(xi)
        except Exception:
            pass
    t = VideoTask(teacher_id=tp.id, title=title, kind="project", subject=display,
                  video_type="Project", status="assigned", proposed_by="admin",
                  proposal_ok="approved", deadline=final_dl,
                  remarks=(payload.get("remarks") or "").strip(),
                  reference=(payload.get("reference") or "").strip(),
                  weekly_quota=weekly_quota, weekly_day=weekly_day,
                  item_source=item_source)
    if _collab_p:
        try: t.collab_teacher_ids = _json_cp.dumps(_collab_p)
        except Exception: pass
    db.add(t)
    db.flush()
    if items:
        _sync_chapters(db, t, items)
    wk = []
    if weekly_quota:
        wk.append("%d videos/week" % weekly_quota)
    if weekly_day:
        wk.append("due every %s" % weekly_day.title())
    scope_lbl = {"pe": "PE chapters only", "tma": "TMA chapters only"}.get(
        chapter_scope, "PE + TMA chapters")
    items_lbl = ("%d video items (%s)" % (len(items), scope_lbl)) if item_source == "syllabus" \
        else "%d custom video items" % len(items)
    _hist_add(t, "assigned", "Project assigned — %s. %s. Final deadline: %s" % (
        ("Weekly: " + " · ".join(wk)) if wk else "No weekly target",
        items_lbl, final_dl.strftime("%d %b %Y, %I:%M %p")))
    if tp.user_id:
        _vt_notify(db, tp.user_id, "New Project — %s" % title,
                   'You have been assigned a new project: "%s" (%d videos). %s'
                   'Final deadline: %s. Paste each video\'s link in My Tasks as '
                   'you complete them.'
                   % (title, len(items),
                      ("Weekly target: " + " · ".join(wk) + ". " if wk else ""),
                      final_dl.strftime("%d %b %Y, %I:%M %p")))
    # Agar ye kisi teacher-proposal se approve hua hai -> us proposal ko yahin
    # positively close karo. Pehle frontend galti se reject-proposal call karta tha
    # jisse proposal card REJECTED dikhta tha aur teacher ko "Not Approved" notification
    # jaata tha. Ab project ban gaya, isliye original proposal row hata do (queue +
    # task list dono se) taaki koi leftover/rejected card na bache.
    try:
        prop_id = int(payload.get("proposal_id") or 0)
    except Exception:
        prop_id = 0
    if prop_id:
        prop = db.query(VideoTask).filter(VideoTask.id == prop_id,
                                          VideoTask.proposal_ok == "pending").first()
        if prop and prop.id != t.id:
            ptp = _teacher_profile(db, prop.teacher_id)
            if ptp and ptp.user_id and ptp.user_id != tp.user_id:
                _vt_notify(db, ptp.user_id, "Video Proposal Approved",
                           'Your proposal "%s" has been approved and assigned as a project.'
                           % (prop.title or "Video"))
            _purge_task_children(db, prop.id)
            db.delete(prop)
    db.commit()
    return {"ok": True, "id": t.id, "teacher": _teacher_name(db, tp.id),
            "total": len(items)}


@router.get("/admin/video-tasks/project-chapters", dependencies=[Depends(_admin_section_guard)])
def vt_admin_project_chapters(subject: str = "", class_level: str = "",
                              scope: str = "", group: str = "", teacher_id: int = 0,
                              db: Session = Depends(get_db), _=Depends(get_admin)):
    """Project assign form ka LIVE preview — syllabus connect on hone pe is
    subject/class/scope me kitne chapters video items banenge. count + sample."""
    subject = (subject or "").strip()
    if not subject:
        return {"count": 0, "titles": [], "source": "none"}
    if class_level not in ("10", "12"):
        class_level = ""
    tp = _teacher_profile(db, teacher_id) if teacher_id else None
    titles, src = _chapters_for(db, tp.id if tp else 0, subject, class_level, scope, group)
    _catp, _ = _chapters_for(db, tp.id if tp else 0, subject, class_level, "", "categories")
    # ambiguous = subject Class 10 aur 12 dono me hai, par class nahi chuni -> admin ko bata do.
    if src == "ambiguous":
        return {"count": 0, "titles": [], "source": "ambiguous", "has_categories": False,
                "need_class": True,
                "message": "Ye subject Class 10 aur 12 dono me hai — pehle class chuno."}
    return {"count": len(titles), "titles": titles[:8], "source": src,
            "has_categories": len(_catp) > 0}


_SPECIAL_ENSURE_TS = [0.0]   # process-wide throttle for the special-tasks self-heal (see vt_admin_special)


def _special_payload(db, kind, summary=False):
    kinds = ("one_shot", "rapid_revision", "project") if kind == "all" else (kind,)
    records = _admin_task_rows(db.query(VideoTask).filter(
        VideoTask.kind.in_(kinds), NOT_YOUTUBER, VideoTask.cancelled.isnot(True)
    ).order_by(VideoTask.created_at.asc()), summary=summary)
    ids = [t.id for t, _ in records]
    thumbs = {t.id for t, has in records if has}
    names = _all_teacher_names(db)
    chapters = {}
    if ids:
        C = VideoTaskChapter
        q = (db.query(C.task_id, C.title, C.link, C.review_status)
             if summary else db.query(C))
        for c in q.filter(C.task_id.in_(ids)).order_by(C.sort.asc(), C.id.asc()):
            chapters.setdefault(c.task_id, []).append(c)
    cc, staff, graphics, events = _vt_batch_maps(db, ids, skip_history=summary)
    grouped = {k: [] for k in kinds}
    for t, _ in records:
        grouped[str(t.kind).strip().lower()].append(_special_out(
            db, t, tname_map=names, ch_map=chapters, cc_map=cc, staff_map=staff,
            gt_map=graphics, ev_map=events, thumb_set=thumbs, summary=summary))
    payload = {k: _merge_special_cards(items) for k, items in grouped.items()}
    if summary:
        for group in payload.values():
            for row in group["tasks"]:
                row["chapters"] = []
    return payload if kind == "all" else payload[kind]


def _merge_special_cards(outs):
    # v115: read-side guarantee — same teacher + same (normalized) subject ke
    # duplicate cards UI me kabhi na dikhen. DB self-heal _dedupe_special karta
    # hai; ye sirf display merge hai (kuch write nahi hota).
    def _nk(x):
        return re.sub(r"\s+", " ", (x or "")).strip().lower()
    seen, merged = {}, []
    for o in outs:
        key = (o.get("teacher_id"), _nk(o.get("subject") or o.get("title")))
        tgt = seen.get(key)
        if tgt is None:
            seen[key] = o
            merged.append(o)
            continue
        have = {_nk(c.get("title")): c for c in tgt.get("chapters", [])}
        for c in (o.get("chapters") or []):
            ck = _nk(c.get("title"))
            if ck not in have:
                tgt["chapters"].append(c)
                have[ck] = c
            elif (c.get("link") or "").strip() and not (have[ck].get("link") or "").strip():
                have[ck].update(c)
        tgt["done"] = sum(1 for c in tgt["chapters"]
                          if (c.get("review_status") == "approved"
                              or (not c.get("review_status") and (c.get("link") or "").strip())))
        tgt["total"] = len(tgt["chapters"])
        tgt["pct"] = round(100 * tgt["done"] / tgt["total"]) if tgt["total"] else 0
        tgt["is_new"] = bool(tgt.get("is_new") or o.get("is_new"))
        if (o.get("last_link_at") or "") > (tgt.get("last_link_at") or ""):
            tgt["last_link_at"] = o["last_link_at"]
    outs = merged
    # NEW wale pehle, phir zyada progress wale
    outs.sort(key=lambda o: (not o["is_new"], -o["pct"], o["teacher"]))
    new_count = sum(1 for o in outs if o["is_new"])
    subjects = sorted({o["subject"] for o in outs if o["subject"]})
    return {"tasks": outs, "new_count": new_count, "subjects": subjects}


@router.get("/admin/video-tasks/special", dependencies=[Depends(_admin_section_guard)])
def vt_admin_special(kind: str = "one_shot", db: Session = Depends(get_db),
                     _=Depends(get_admin), summary: bool = False,
                     background_tasks: BackgroundTasks = None):
    """Return the current snapshot. Repair work runs after the HTTP response."""
    if kind not in ("one_shot", "rapid_revision", "project", "all"):
        raise HTTPException(400, "Invalid kind")
    _after_admin_read(background_tasks, "special")
    return _special_payload(db, kind, summary=summary)


@router.post("/admin/video-tasks/{task_id}/seen", dependencies=[Depends(_admin_section_guard)])
def vt_admin_seen(task_id: int, db: Session = Depends(get_db), _=Depends(get_admin)):
    t = db.query(VideoTask).filter(VideoTask.id == task_id).first()
    if not t:
        raise HTTPException(404, "Task not found")
    t.admin_seen_at = _now_ist()
    db.commit()
    return {"ok": True}


@router.get("/admin/video-tasks/report.csv", dependencies=[Depends(_admin_section_guard)])
def vt_report_csv(teacher_id: int = 0, status: str = "", channel_id: int = 0,
                  video_type: str = "",
                  db: Session = Depends(get_db), _=Depends(get_admin)):
    import csv
    import io
    q = db.query(VideoTask).filter(VideoTask.proposal_ok != "pending", NOT_SPECIAL, NOT_YOUTUBER,
                                   VideoTask.cancelled.isnot(True))
    if teacher_id:
        q = q.filter(VideoTask.teacher_id == teacher_id)
    if status:
        q = q.filter(VideoTask.status == status)
    if channel_id:
        q = q.filter(VideoTask.channel_id == channel_id)
    if video_type:
        q = q.filter(VideoTask.video_type == video_type)
    tasks = q.order_by(VideoTask.created_at.desc()).all()
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["ID", "Title", "Teacher", "Channel", "Type", "Deadline", "Status",
                "Submitted At", "On Time", "Reshoots", "Review Remarks", "Created"])
    for t in tasks:
        w.writerow([
            t.id, t.title, _teacher_name(db, t.teacher_id), t.channel_name or "",
            getattr(t, "video_type", "") or "",
            t.deadline.strftime("%d %b %Y %H:%M") if t.deadline else "",
            t.status,
            t.submitted_at.strftime("%d %b %Y %H:%M") if t.submitted_at else "",
            ("Yes" if t.on_time else ("No" if t.on_time is False else "")),
            t.reject_count or 0, (t.review_remarks or "").replace("\n", " "),
            t.created_at.strftime("%d %b %Y") if t.created_at else "",
        ])
    return Response(
        content=buf.getvalue(), media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=video_tasks_report.csv"})


# =============================================================
# TEACHER — MY TASKS / PROPOSE / SUBMIT
# =============================================================
def _get_tp(current_user, db):
    from sqlalchemy.orm import defer
    tp = db.query(TeacherProfile).options(defer(TeacherProfile.photo_b64)).filter(
        TeacherProfile.user_id == current_user.id).first()
    if not tp:
        raise HTTPException(404, "Teacher profile not found")
    return tp


_TEACHER_ENSURE_TS = {}


def _teacher_project_maintenance(tid):
    """Reconcile auto-projects after the read in a separate session."""
    from database import SessionLocal
    from sqlalchemy.orm import defer
    job = ("teacher", tid)
    # Reserve only when the callback starts. A failed response can discard its
    # callbacks, so a reservation made at enqueue time could live indefinitely.
    with _ADMIN_TASK_JOB_LOCK:
        if job in _ADMIN_TASK_RUNNING or time.time() - _TEACHER_ENSURE_TS.get(tid, 0) <= 180:
            return
        _ADMIN_TASK_RUNNING.add(job)
    try:
        with SessionLocal() as db:
            tp = db.get(TeacherProfile, tid, options=[defer(TeacherProfile.photo_b64)])
            if tp:
                _ensure_special_teacher(db, tp)
                with _ADMIN_TASK_JOB_LOCK:
                    _TEACHER_ENSURE_TS[tid] = time.time()
    except Exception:
        import logging
        logging.getLogger(__name__).exception("Teacher project maintenance failed")
    finally:
        with _ADMIN_TASK_JOB_LOCK:
            _ADMIN_TASK_RUNNING.discard(job)


def _teacher_task_open(t):
    """Keep final review decisions visible in history without requesting another submission."""
    return (not t.no_resubmit and t.status in VT_OPEN_STATUSES
            and t.proposal_ok not in ("pending", "rejected"))


@router.get("/teacher/video-tasks/my")
def vt_my_tasks(db: Session = Depends(get_db), current_user=Depends(get_teacher),
                compact: bool = False, banner: bool = False, background_tasks: BackgroundTasks = None):
    from sqlalchemy.orm import defer, load_only
    if background_tasks is not None:
        _after_admin_read(background_tasks, "reminders")
    else:
        _vt_sweep(db)
    deferred = (banner or compact) and background_tasks is not None
    profile = (db.query(TeacherProfile.id, TeacherProfile.urgent_enabled) if deferred else
               db.query(TeacherProfile).options(defer(TeacherProfile.photo_b64)))
    tp = profile.filter(TeacherProfile.user_id == current_user.id).first()
    if not tp:
        raise HTTPException(404, "Teacher profile not found")
    tid = tp.id
    # Dashboard and compact list reads return the current assignments immediately.
    # Keep the original synchronous setup for legacy requests and direct callers.
    job = ("teacher", tid)
    with _ADMIN_TASK_JOB_LOCK:
        due = job not in _ADMIN_TASK_RUNNING and time.time() - _TEACHER_ENSURE_TS.get(tid, 0) > 180
        if due and not deferred:
            _ADMIN_TASK_RUNNING.add(job)
    if due and deferred:
        background_tasks.add_task(_teacher_project_maintenance, tid)
    elif due:
        try:
            _ensure_special_teacher(db, tp)
            with _ADMIN_TASK_JOB_LOCK:
                _TEACHER_ENSURE_TS[tid] = time.time()
        finally:
            with _ADMIN_TASK_JOB_LOCK:
                _ADMIN_TASK_RUNNING.discard(job)
    V = VideoTask
    scope = (or_(V.teacher_id == tid, V.collab_teacher_ids.like('%' + str(tid) + '%')),
             V.cancelled.isnot(True))
    regular = (*scope, or_(NOT_SPECIAL, V.kind == "urgent"))
    if banner:
        rows = db.query(V.id,V.teacher_id,V.collab_teacher_ids,V.status,V.title,V.channel_name,
                        V.deadline,V.streaming,V.content_format).filter(
            *regular,V.status.in_(VT_OPEN_STATUSES),V.no_resubmit.isnot(True),
            or_(V.proposal_ok == None,V.proposal_ok.notin_(["pending","rejected"]))
        ).order_by(V.created_at.desc(), V.id.desc())
        rows = [r for r in rows if tid in _collab_all_ids(r)]
        now = _now_ist()
        nxt = min((r for r in rows if r.deadline),key=lambda r:r.deadline,default=None)

        # Use the nearest coming deadline for recording work. A stale overdue
        # item must not permanently mask this week's shoots. Keep the earlier
        # next_deadline contract for older clients and for all-assignment counts.
        def shoot_order(row):
            if not row.deadline:
                return (2, 0)
            seconds = (row.deadline - now).total_seconds()
            return (0, seconds) if seconds >= 0 else (1, -seconds)

        shoot = min((r for r in rows if (r.streaming or "").strip().lower() != "live"
                     and (r.content_format or "").strip().lower() != "live"),
                    key=shoot_order, default=None)

        def summary(row):
            if not row:
                return None
            return {"title":row.title, "channel":row.channel_name or "",
                    "deadline_nice":row.deadline.strftime("%d %b %Y, %I:%M %p") if row.deadline else "",
                    "seconds_left":int((row.deadline-now).total_seconds()) if row.deadline else None}

        return {"active":len(rows), "next_deadline":summary(nxt),
                "next_shoot":dict(summary(shoot),id=shoot.id,status=shoot.status) if shoot else None}
    groups = _admin_task_rows(db.query(V).filter(*regular).order_by(V.created_at.desc()),omit_media=compact)
    tasks = [t for t,_ in groups if tid in _collab_all_ids(t)]
    projects = _admin_task_rows(db.query(V).filter(*scope,V.kind.in_(["one_shot","rapid_revision","project"]))
                                .order_by(V.kind.asc(),V.subject.asc()), omit_media=compact)
    spts = [t for t,_ in projects if tid in _collab_all_ids(t) and
            (t.kind == "project" or (t.subject or "").strip().lower() not in ("","all subjects"))]
    active = [t for t in tasks if _teacher_task_open(t)]
    active.sort(key=lambda t: t.deadline or datetime.max)
    active_ids = {t.id for t in active}
    rest = [t for t in tasks if t.id not in active_ids]
    _mtids = [t.id for t in tasks]
    _sp_ids = [t.id for t in spts]
    comments,staff,graphics,events = _vt_batch_maps(db,_mtids+_sp_ids,prefer_delivered=True)
    maps = dict(tname_map=_all_teacher_names(db),cc_map=comments,staff_map=staff,gt_map=graphics,
                ev_map=events,thumb_set={t.id for t,has in groups+projects if has},omit_media=compact)
    out = [_task_out(db,t,**maps) for t in active+rest]
    deadline = dict(out[0]) if active else None
    if compact and deadline and not active[0].deadline:
        deadline = None
    # creative-brief availability — one batch query so each card knows whether a brief already exists
    try:
        from models import CreativeEditingBrief as _CB
        _bset = set()
        if _mtids:
            for (_bid,) in (db.query(_CB.video_task_id)
                            .filter(_CB.video_task_id.in_(_mtids), _CB.chapter_id == None,
                                    _CB.is_active == True).all()):
                _bset.add(_bid)
        for _o in out:
            _o["has_creative_brief"] = (_o.get("id") in _bset)
    except Exception:
        pass
    # teacher ke apne stats: kitni upload hui, pending, on-time, delayed + is mahine type-wise
    now = _now_ist()
    real = [t for t in tasks if t.proposal_ok not in ("pending", "rejected")]
    subs = [t for t in real if t.submitted_at]
    month_type = {}
    for t in subs:
        if t.submitted_at and t.submitted_at.year == now.year and t.submitted_at.month == now.month:
            k = (getattr(t, "video_type", "") or "").strip() or "Uncategorized"
            month_type[k] = month_type.get(k, 0) + 1
    _t_completed = sum(1 for t in real if (t.status or "") in VT_COMPLETED_STATUSES)
    _t_review = sum(1 for t in real if (t.status or "") == "submitted")
    _t_pending = len(active)  # only assignments requiring teacher action
    stats = {
        "assigned": len(real),          # total tasks assigned to this teacher
        "completed": _t_completed,      # approved / editing / uploaded (sach me poori)
        "under_review": _t_review,      # submitted, admin approval baaki
        "pending": _t_pending,          # abhi kaam baaki hai
        "uploaded": sum(1 for t in real if t.status == "uploaded"),  # backward-compat
        "submitted": len(subs),
        "on_time": sum(1 for t in subs if _live_on_time(t)),
        # Delayed = late-submitted (current deadline se) OR open task jiski deadline nikal gayi
        "delayed": sum(1 for t in real
                       if (_live_on_time(t) is False) or
                       (_teacher_task_open(t) and t.deadline and t.deadline < now)),
        "not_completed": sum(1 for t in real if t.status == "not_completed"),
        "month_types": month_type,
    }
    _sp_chm = {}
    if _sp_ids:
        # _special_out and the lifecycle rules need only this projection. Avoid
        # pulling audit logs, thumbnail history and production briefs per chapter.
        C = VideoTaskChapter
        fields = (C.id, C.task_id, C.title, C.link, C.submitted_at, C.edit_status,
                  C.review_status, C.review_note, C.editor_id, C.graphics_id, C.edit_state,
                  C.lifecycle, C.youtube_url, C.published_at, C.edited_link, C.edited_at,
                  C.qc_status, C.qc_note, C.edit_review_status, C.edit_review_note,
                  C.edit_reviewer_name, C.edit_review_rating, C.thumbnail_link,
                  C.gfx_state, C.vintage, C.changed_at, C.thumb_refs, C.thumb_instructions,
                  C.thumb_candidates, C.thumb_direct, C.thumb_credited_by, C.thumb_approved_at)
        for c in (db.query(C).options(load_only(*fields)).filter(C.task_id.in_(_sp_ids))
                  .order_by(C.sort.asc(), C.id.asc()).all()):
            _sp_chm.setdefault(c.task_id, []).append(c)
    special_all = [_special_out(db, t, ch_map=_sp_chm, **maps) for t in spts]
    # Bulletproof display dedup: DB me duplicate ho (alag spelling/spacing/id) to bhi
    # teacher ko (kind + class-aware subject) ke hisaab se SIRF EK card dikhe —
    # sabse zyada progress (done chapters) wala. DB merge alag se _ensure_special_teacher me.
    _seen = {}
    for so in special_all:
        # PROJECTS har ek alag entity hain (title/id se) — inhe subject ke naam pe KABHI merge
        # na karo, warna ek hi subject ke do project (jaise B.A Sem 1 vs Sem 5 History) me se
        # ek gayab ho jaata tha. One Shot / Rapid Revision hi per-subject dedup hote hain.
        if so.get("kind") == "project":
            _seen[("project", so.get("id"))] = so
            continue
        _b, _c = _display_base_cls(so.get("subject") or "")
        key = (so.get("kind"), _subj_ident(_b, _c))
        cur = _seen.get(key)
        if cur is None or (so.get("done", 0) > cur.get("done", 0)):
            _seen[key] = so
    special = sorted(_seen.values(),
                     key=lambda s: (s.get("kind") or "", s.get("subject") or ""))
    return {"tasks": out, "stats": stats, "special": special,
            "urgent_enabled": (getattr(tp, "urgent_enabled", True) is not False),
            "next_deadline": deadline}


@router.post("/teacher/video-tasks/propose")
def vt_propose(payload: dict = Body(...), db: Session = Depends(get_db),
               current_user=Depends(get_teacher)):
    tp = _get_tp(current_user, db)
    title = (payload.get("title") or "").strip()
    if not title:
        raise HTTPException(400, "A video title is required")
    ch = None
    cid = payload.get("channel_id")
    if cid:
        ch = db.query(VideoChannel).filter(VideoChannel.id == int(cid)).first()
    # Task ya Project propose + scope (complete chapter / N videos) -> readable remark
    ptype = (payload.get("propose_type") or "task").strip().lower()
    scope = (payload.get("project_scope") or "").strip().lower()
    vcount = str(payload.get("video_count") or "").strip()
    # teacher ne konse subject/class ke liye project maanga — admin approve modal me
    # auto pre-fill hoga (aur timetable se sahi chapters aayenge)
    psub = (payload.get("subject") or "").strip()
    pcls = (payload.get("class_level") or "").strip()
    if pcls not in ("10", "12"):
        pcls = ""
    subj_store = (("%s %s" % (psub, pcls)).strip() if pcls else psub) if psub else ""
    subj_label = (("%s · Class %s" % (psub, pcls)) if pcls else psub) if psub else ""
    if ptype == "project":
        if scope == "chapter":
            req = "Requested: PROJECT — complete chapter (from timetable)"
        elif scope == "videos":
            items = payload.get("video_items") or []
            items = [str(x).strip() for x in items if str(x or "").strip()]
            if items:
                req = ("Requested: PROJECT — set of %d videos:\n" % len(items)
                       + "\n".join("%d. %s" % (i + 1, v) for i, v in enumerate(items)))
            else:
                req = "Requested: PROJECT — %s videos" % (vcount or "4-5")
        else:
            req = "Requested: PROJECT"
        if subj_label:
            req += "\nSubject: " + subj_label
    else:
        req = "Requested: TASK — single video"
        if subj_label:
            req += "\nSubject: " + subj_label
    # collab (multiple teachers) — teacher doosre teachers ke saath propose kar sakta hai.
    # Proposal par hi store; approve hone par task inhi teachers ko dikhega (dobara set nahi karna padta).
    import json as _json_p
    _collab_p = []
    for x in (payload.get("collab_teacher_ids") or []):
        try:
            xi = int(x)
        except Exception:
            continue
        if xi and xi != tp.id and xi not in _collab_p:
            _tt = db.query(TeacherProfile).filter(TeacherProfile.id == xi).first()
            if _tt:
                _collab_p.append(xi)
    if _collab_p:
        req += "\nCollab with %d more teacher(s)" % len(_collab_p)
    t = VideoTask(teacher_id=tp.id, title=title,
                  channel_id=ch.id if ch else None,
                  channel_name=ch.name if ch else "",
                  video_type=(payload.get("video_type") or "").strip(),
                  thumbnail_b64=_checked_b64(payload),
                  thumbnail_link=(payload.get("thumbnail_link") or "").strip(),
                  streaming=(payload.get("streaming") or "").strip(),
                  reference=(payload.get("reference") or "").strip(),
                  remarks=req, subject=subj_store,
                  deadline=_parse_deadline(payload.get("expected_deadline")),
                  status="proposal", proposed_by="teacher", proposal_ok="pending")
    if _collab_p:
        try: t.collab_teacher_ids = _json_p.dumps(_collab_p)
        except Exception: pass
    db.add(t)
    _hist_add(t, "proposal", "Proposed by teacher")
    import production_core as _pc
    import json as _pjson
    db.flush()
    # multiple reference thumbnails -> proposal_refs (JSON array of URLs)
    _refs = payload.get("reference_thumbnails") or []
    if isinstance(_refs, list) and _refs:
        try:
            _ru = _pc.save_images(db, t, _refs, "reference", None, None, return_urls=True) or []
            if _ru:
                t.proposal_refs = _pjson.dumps(_ru)
        except Exception:
            pass
    # multiple slides (pdf/ppt) -> proposal_slides (JSON array of {url,name})
    _slides = payload.get("slides") or []
    if isinstance(_slides, list) and _slides:
        try:
            _out = []
            for _s in _slides[:6]:
                _d = _s.get("data") if isinstance(_s, dict) else _s
                _nm = (_s.get("name") if isinstance(_s, dict) else "slide") or "slide"
                if not _d:
                    continue
                _su = _pc.save_images(db, t, [_d], "slide", None, None, return_urls=True) or []
                if _su:
                    _out.append({"url": _su[0], "name": _nm[:280]})
            if _out:
                t.proposal_slides = _pjson.dumps(_out)
                t.proposal_slide = _out[0]["url"]
                t.proposal_slide_name = _out[0]["name"]
        except Exception:
            pass
    _mn = (payload.get("media_note") or "").strip()
    if _mn:
        try:
            t.proposal_media_note = _mn[:990]
        except Exception:
            pass
    uname = db.query(User).filter(User.id == tp.user_id).first()
    admins = db.query(User).filter(User.role == "admin", User.is_active == True).all()
    for a in admins:
        _vt_notify(db, a.id, "🎬 New Video Proposal",
                   f'{(uname.name if uname else "A teacher")} proposed a video: "{title}". '
                   f'Review it in Task Manager to assign a thumbnail and deadline.')
    db.commit()
    return {"ok": True, "id": t.id}


@router.post("/teacher/video-tasks/urgent")
def vt_urgent(payload: dict = Body(...), db: Session = Depends(get_db),
              current_user=Depends(get_teacher)):
    """Urgent video: teacher seedha title + channel + video link + upload deadline daalta hai.
    Koi approval nahi — turant submitted. Production manager ka flow same (approve/status/YT link).
    on-time = teacher ki di hui deadline tak UPLOAD hua ya nahi (upload pe compute hota hai)."""
    tp = _get_tp(current_user, db)
    if getattr(tp, "urgent_enabled", True) is False:
        raise HTTPException(403, "Urgent video submission is disabled for your account. Please propose the video instead.")
    title = (payload.get("title") or "").strip()
    if not title:
        raise HTTPException(400, "A video title is required")
    link = (payload.get("link") or payload.get("submitted_link") or "").strip()
    cid = payload.get("channel_id")
    ch = db.query(VideoChannel).filter(VideoChannel.id == int(cid)).first() if cid else None
    dl = _parse_deadline(payload.get("deadline"))
    now = _now_ist()
    t = VideoTask(teacher_id=tp.id, title=title, kind="urgent",
                  channel_id=ch.id if ch else None, channel_name=ch.name if ch else "",
                  video_type=(payload.get("video_type") or "").strip(),
                  streaming=(payload.get("streaming") or "").strip(),
                  deadline=dl,
                  submitted_link=link, submitted_at=(now if link else None),
                  on_time=None,
                  status=("submitted" if link else "assigned"),
                  proposed_by="teacher", proposal_ok="approved", reviewed=False)
    db.add(t)
    _hist_add(t, "urgent", "Urgent video submitted by teacher")
    uname = db.query(User).filter(User.id == tp.user_id).first()
    admins = db.query(User).filter(User.role == "admin", User.is_active == True).all()
    for a in admins:
        _vt_notify(db, a.id, "\U0001F6A8 Urgent Video Submitted",
                   f'{(uname.name if uname else "A teacher")} submitted an URGENT video: "{title}". '
                   f'Review it in Task Manager \u2192 Urgent Videos.')
    db.commit()
    return {"ok": True, "id": t.id}


@router.post("/teacher/video-tasks/{task_id}/submit")
def vt_submit(task_id: int, payload: dict = Body(...), db: Session = Depends(get_db),
              current_user=Depends(get_teacher)):
    tp = _get_tp(current_user, db)
    t = db.query(VideoTask).filter(VideoTask.id == task_id).first()
    if not t or tp.id not in _collab_all_ids(t):
        raise HTTPException(404, "Task not found")
    if (getattr(t, "kind", "normal") or "normal") != "normal":
        raise HTTPException(400, "For One Shot / Rapid Revision tasks, paste the link next to each chapter")
    if t.cancelled or not _teacher_task_open(t):
        raise HTTPException(400, "This task is not open for submission")
    link = (payload.get("link") or "").strip()
    if not link:
        raise HTTPException(400, "Please paste the drive link of your video")
    now = _now_ist()
    t.submitted_link = link
    t.submitted_at = now
    t.submitted_by = tp.id
    try:
        t.submitted_by_role = "teacher"
        t.submitted_by_name = (current_user.name if getattr(current_user, "name", None) else "Teacher")
    except Exception:
        pass
    t.status = "submitted"
    t.reviewed = False
    t.on_time = bool(t.deadline and now <= t.deadline)
    _hist_add(t, "submitted", "Video link submitted — " + ("on time" if t.on_time else "delayed"))
    if t.on_time:
        _vt_notify(db, tp.user_id, "🎉 Great Job — Submitted On Time",
                   f'Excellent work! Your video "{t.title}" was submitted before the deadline. '
                   f'Keep up the great consistency!')
    elif not t.warned_overdue:
        t.warned_overdue = True
        _vt_notify(db, tp.user_id, "Late Submission Noted",
                   f'Your video "{t.title}" was submitted after the deadline. '
                   f'Repeated delays may affect your payout.')
    uname = db.query(User).filter(User.id == tp.user_id).first()
    admins = db.query(User).filter(User.role == "admin", User.is_active == True).all()
    for a in admins:
        _vt_notify(db, a.id, "📥 Video Submitted for Checking",
                   f'{(uname.name if uname else "A teacher")} submitted the video '
                   f'"{t.title}" ({"on time" if t.on_time else "delayed"}). '
                   f'Please review it in Task Manager.')
    # Production bridge: if this task is tracked by the production system, advance
    # its lifecycle so it appears in PM Review (never breaks the legacy flow).
    try:
        if getattr(t, "lifecycle", "") in ("creator_assigned", "creator_working",
                                            "changes_required", "reshoot_required"):
            import production_core as _pc
            _pc.set_state(db, t, "pm_review", actor=current_user, event="teacher_submitted",
                          meta={"link": link, "note": "Video submitted" + ("" if t.on_time else " (delayed)")})
            _pc.notify_pms(db, "Video Submitted for Review",
                           f'{(uname.name if uname else "A teacher")} submitted "{t.title}" — ready for PM review.',
                           "production", link=str(t.id))
    except Exception:
        pass
    # OPTIONAL creative editing brief attached with the source video (never blocks submission)
    try:
        _cbp = payload.get("creative_brief")
        if _cbp:
            import production_core as _pcb
            _pcb.attach_creative_brief(db, "task", t.id, None, current_user, "teacher", _cbp,
                                       task_for_timeline=(t if (getattr(t, "lifecycle", "") or "") else None),
                                       editor_started=False, title=(t.title or ""))
    except Exception:
        pass
    db.commit()
    return {"ok": True, "on_time": t.on_time}


@router.post("/teacher/video-tasks/{task_id}/chapter-link")
def vt_chapter_link(task_id: int, payload: dict = Body(...), db: Session = Depends(get_db),
                    current_user=Depends(get_teacher)):
    """One Shot / Rapid Revision special task — chapter/subject row pe video link.
    Approval NAHI chahiye; progress auto. 100% pe task complete + admin ko NEW blink."""
    tp = _get_tp(current_user, db)
    t = db.query(VideoTask).filter(VideoTask.id == task_id).first()
    if not t or tp.id not in _collab_all_ids(t) or (getattr(t, "kind", "") or "") not in ("one_shot", "rapid_revision", "project"):
        raise HTTPException(404, "Special task not found")
    cid = int(payload.get("chapter_id") or 0)
    row = (db.query(VideoTaskChapter)
           .filter(VideoTaskChapter.id == cid,
                   VideoTaskChapter.task_id == t.id).first())
    if not row:
        raise HTTPException(404, "Chapter not found in this task")
    link = (payload.get("link") or "").strip()
    now = _now_ist()
    had_link = bool((row.link or "").strip())
    # v91: blank link = REMOVE karna allowed hai (galat/test link hatane ke liye);
    # existing link pe naya link = UPDATE bhi allowed hai.
    if not link and not had_link:
        raise HTTPException(400, "Please paste the video link")
    removing = bool(not link and had_link)
    first_time = not had_link
    if removing:
        row.link = ""
        row.submitted_at = None
        row.edit_status = ""
        row.review_status = ""
        row.review_note = ""
    else:
        row.link = link
        row.submitted_at = now
        row.review_status = "pending"      # PM/admin approval chahiye (task jaisa) — auto-done nahi
        row.review_note = ""
        if first_time and _ch_status(row) == "editing_soon":
            row.edit_status = "editing_soon"   # nayi recording — editing karwani hai
    row.changed_at = now                       # admin ko changed-link blink
    t.last_link_at = now
    chs = (db.query(VideoTaskChapter)
           .filter(VideoTaskChapter.task_id == t.id).all())
    done = sum(1 for c in chs if _ch_approved(c))
    pending = sum(1 for c in chs if _ch_review(c) == "pending")
    total = len(chs)
    if removing:
        _hist_add(t, "progress", '"%s" video link removed (%d/%d approved)' % (row.title, done, total))
    elif first_time:
        _hist_add(t, "progress", '"%s" video submitted for review (%d/%d approved)' % (row.title, done, total))
    else:
        _hist_add(t, "progress", '"%s" video re-submitted for review (%d/%d approved)' % (row.title, done, total))
    _recompute_special_completion(db, t)
    # OPTIONAL per-chapter creative editing brief (independent of the parent project)
    try:
        _cbp = payload.get("creative_brief")
        if _cbp and not removing:
            import production_core as _pcb
            _pcb.attach_creative_brief(db, "project_chapter", t.id, row.id, current_user, "teacher", _cbp,
                                       task_for_timeline=t, editor_started=False,
                                       title=(row.title or t.title or ""))
    except Exception:
        pass
    db.commit()
    return {"ok": True, "done": done, "total": total, "pending": pending,
            "completed": bool(total and done == total),
            "review_status": _ch_review(row)}


@router.post("/admin/video-tasks/chapter-review", dependencies=[Depends(_admin_section_guard)])
def vt_admin_chapter_review(payload: dict = Body(...), db: Session = Depends(get_db),
                            _=Depends(get_admin)):
    """Admin approves / sends back a single project video."""
    return _do_chapter_review(db, payload.get("chapter_id"), payload.get("action"),
                              payload.get("note") or payload.get("remarks") or "")


@router.post("/admin/video-tasks/chapter-status", dependencies=[Depends(_admin_section_guard)])
def vt_admin_chapter_status(payload: dict = Body(...), db: Session = Depends(get_db),
                            _=Depends(get_admin)):
    """Production team — kisi bhi special task (One Shot / Rapid Revision /
    Project) ke chapter/video ka EDIT STATUS set karo:
    editing_soon (editing karwani hai) -> editing_done (edited rakhi hai) ->
    uploaded (upload ho gayi). Sirf link wale chapters pe."""
    cid = int(payload.get("chapter_id") or 0)
    status = (payload.get("status") or "").strip()
    if status not in CHAPTER_EDIT_STATUSES:
        raise HTTPException(400, "Invalid status — use editing_soon / editing_done / uploaded")
    row = (db.query(VideoTaskChapter)
           .filter(VideoTaskChapter.id == cid).first())
    if not row:
        raise HTTPException(404, "Chapter not found")
    if not (row.link or "").strip():
        raise HTTPException(400, "Video link is not submitted yet — status can be set only after that")
    # INVARIANT: "uploaded" ka matlab video YouTube par LIVE hai. Pehle sirf drive/shooting `link`
    # hone par bhi uploaded set ho jaata tha (data galat — views-sync/student-notify toot-te the).
    # Ab uploaded tabhi jab ek VALID YouTube URL persist ho. Purane records par koi asar nahi (ye
    # check sirf NAYE transition par chalta hai).
    if status == "uploaded":
        _yt = (getattr(row, "youtube_url", "") or "").strip()
        if not _yt_extract_id(_yt):
            raise HTTPException(400, "Post a valid YouTube link first — “Uploaded” means the video is live on YouTube, not just a drive/shooting link.")
    t = db.query(VideoTask).filter(VideoTask.id == row.task_id).first()
    if not t or (getattr(t, "kind", "") or "") not in ("one_shot", "rapid_revision", "project"):
        raise HTTPException(404, "Special task not found")
    old = _ch_status(row)
    if old == status:
        return {"ok": True, "chapter_id": cid, "status": status, "changed": False}
    row.edit_status = status
    lbl = {"editing_soon": "To Edit", "editing_done": "Edited",
           "uploaded": "Uploaded"}[status]
    old_lbl = {"editing_soon": "To Edit", "editing_done": "Edited",
               "uploaded": "Uploaded"}.get(old, "—")
    _hist_add(t, "progress", '"%s" production status: %s → %s' % (row.title, old_lbl, lbl))
    db.commit()
    return {"ok": True, "chapter_id": cid, "status": status, "changed": True}


# =============================================================
# REAL-TIME YOUTUBE VIEWS — link post + fetch + stats + graphs
# =============================================================
import urllib.request as _urlreq
import urllib.parse as _urlparse

_YT_ID_RX = re.compile(
    r"(?:youtu\.be/|youtube\.com/(?:watch\?(?:.*&)?v=|embed/|shorts/|live/|v/))([A-Za-z0-9_-]{11})")


def _yt_extract_id(url):
    """YouTube URL (watch / youtu.be / shorts / embed / live) se 11-char video id."""
    u = (url or "").strip()
    if not u:
        return ""
    m = _YT_ID_RX.search(u)
    if m:
        return m.group(1)
    if re.fullmatch(r"[A-Za-z0-9_-]{11}", u):
        return u
    try:
        q = _urlparse.urlparse(u)
        vid = _urlparse.parse_qs(q.query).get("v", [""])[0]
        if re.fullmatch(r"[A-Za-z0-9_-]{11}", vid or ""):
            return vid
    except Exception:
        pass
    return ""


def _yt_get_key(db):
    from models import AppSetting
    try:
        row = db.query(AppSetting).filter(AppSetting.key == "youtube_api_key").first()
        return (row.value or "").strip() if row else ""
    except Exception:
        return ""


def _yt_fetch_views(video_ids, key):
    """YouTube Data API v3 videos.list(part=statistics) -> {id: views}. Batched 50.
    Poora guarded: key na ho / network fail -> {} (kabhi crash nahi)."""
    out = {}
    ids = [i for i in (video_ids or []) if i]
    if not ids or not key:
        return out
    for i in range(0, len(ids), 50):
        chunk = ids[i:i + 50]
        url = ("https://www.googleapis.com/youtube/v3/videos?part=statistics&id="
               + ",".join(chunk) + "&key=" + _urlparse.quote(key))
        try:
            req = _urlreq.Request(url, headers={"Accept": "application/json"})
            with _urlreq.urlopen(req, timeout=12) as r:
                data = json.loads(r.read().decode("utf-8"))
            for item in (data.get("items") or []):
                vid = item.get("id")
                vc = ((item.get("statistics") or {}).get("viewCount"))
                if vid is not None and vc is not None:
                    try:
                        out[vid] = int(vc)
                    except Exception:
                        pass
        except Exception:
            continue
    return out


def _vt_parse_dt(s):
    if not s:
        return None
    for f in ("%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(s, f)
        except Exception:
            pass
    return None


def _views_at(db, task_id, before_dt):
    """Given time se pehle (ya us waqt) ka latest snapshot views. None agar koi nahi."""
    from models import VideoViewSnapshot
    if not before_dt:
        return None
    r = (db.query(VideoViewSnapshot)
         .filter(VideoViewSnapshot.task_id == task_id,
                 VideoViewSnapshot.captured_at <= before_dt)
         .order_by(VideoViewSnapshot.captured_at.desc()).first())
    return int(r.views) if r else None


def _vt_period_bounds(range_key, frm, to):
    """(start, end) datetimes. range_key: today | 7d | month | custom | all."""
    now = datetime.utcnow()
    rk = (range_key or "").strip().lower()
    if rk == "today":
        return now.replace(hour=0, minute=0, second=0, microsecond=0), None
    if rk in ("7d", "week", "last7"):
        return now - timedelta(days=7), None
    if rk in ("month", "30d", "last30"):
        return now - timedelta(days=30), None
    if rk == "custom":
        return _vt_parse_dt(frm), _vt_parse_dt(to)
    return None, None   # all-time


def _vt_task_period_views(db, t, period_start, period_end):
    """Is video ke period me views: (end ya current) - (period_start pe baseline).
    Baseline na mile (tracking period ke andar shuru hui) to 0 -> saare views period ke."""
    cur = int(t.yt_views or 0)
    if period_end:
        e = _views_at(db, t.id, period_end)
        if e is not None:
            cur = e
    if period_start:
        b = _views_at(db, t.id, period_start)
        base = b if b is not None else 0
        return max(0, cur - base)
    return cur


def _vt_category(t):
    """Video ka type category (short/live/one_shot/recorded/long) + label — breakdown ke liye."""
    kind = (t.kind or "normal")
    if kind in ("one_shot", "rapid_revision", "project"):
        return ("one_shot", "One Shot / Revision")
    vt = (t.video_type or "").lower()
    if "short" in vt:
        return ("short", "Shorts")
    if "live" in vt or (getattr(t, "streaming", "") or "").lower() == "live":
        return ("live", "YouTube Live")
    if "record" in vt:
        return ("recorded", "Recorded")
    return ("long", "Long Video")


def _vt_views_stats(db, teacher_id=None, period_start=None, period_end=None, *, compact=False):
    """Totals + per-video (+thumb) + per-teacher + highest + all-teacher leaderboard + by-type.
    period_start/end diye ho to views = us period me GAINED (snapshot delta).
    Collab video -> team-specific bucket ("Collab: A + B"): SAME team merge, ALAG team alag.
    teacher_id diya ho to collab-member wali videos bhi us teacher ke scope me aati hain."""
    compact = bool(compact and teacher_id)
    if compact:
        from models import VideoViewSnapshot as S
        V = VideoTask
        q = db.query(V.id,V.title,V.teacher_id,V.collab_teacher_ids,V.status,V.kind,V.subject,V.video_type,
                     V.streaming,V.channel_name,V.youtube_url,V.yt_views,V.yt_views_at,V.thumbnail_link,
                     (func.length(V.thumbnail_b64)>0).label("has_thumb")).filter(V.cancelled.isnot(True))
        # Keep the shared comparison chart. Private unfinished tasks are only needed for the owner.
        candidates = q.filter(or_(V.youtube_url!="",V.teacher_id==teacher_id,
                                  V.collab_teacher_ids.like("%"+str(teacher_id)+"%"))).all()
        vids_all = [t for t in candidates if t.youtube_url]
        def totals_at(bound):
            if not bound or not vids_all:
                return {}
            latest = (db.query(S.task_id,func.max(S.captured_at).label("stamp"))
                      .filter(S.task_id.in_([t.id for t in vids_all]),S.captured_at<=bound)
                      .group_by(S.task_id).subquery())
            return {tid:int(count or 0) for tid,count in
                    db.query(S.task_id,S.views).join(latest,(S.task_id==latest.c.task_id)&
                                                      (S.captured_at==latest.c.stamp)).order_by(S.id)}
        starts,ends = totals_at(period_start),totals_at(period_end)
    else:
        vids_all = [t for t in db.query(VideoTask).all()
                    if (t.youtube_url or "") and not bool(getattr(t, "cancelled", False))]
    tp_ids = set()
    for t in vids_all:
        if t.teacher_id:
            tp_ids.add(t.teacher_id)
        for cid in _collab_extra_ids(t):
            tp_ids.add(cid)
    tp_ids = list(tp_ids)
    tmap = {}
    if compact and tp_ids:
        tmap = {pid:n if uid else "Teacher #%d"%pid for pid,uid,n in
                db.query(TeacherProfile.id,User.id,User.name).outerjoin(User,User.id==TeacherProfile.user_id)
                .filter(TeacherProfile.id.in_(tp_ids))}
    elif tp_ids:
        for tp in db.query(TeacherProfile).filter(TeacherProfile.id.in_(tp_ids)).all():
            u = db.query(User).filter(User.id == tp.user_id).first()
            tmap[tp.id] = (u.name if u else ("Teacher #%d" % tp.id))

    def _cnames(t):
        return sorted({tmap[cid] for cid in _collab_all_ids(t) if cid in tmap}) if _collab_extra_ids(t) else []

    def _vname(t):
        # collab video -> team-specific label. Same collab team wali videos ek bar me merge,
        # alag team wali alag bar. Non-collab -> primary teacher ka naam.
        if _collab_extra_ids(t):
            nms = _cnames(t)
            return ("Collab: " + " + ".join(nms)) if nms else "Collab"
        nm = tmap.get(t.teacher_id)
        if nm:
            return nm
        # teacher resolve nahi hua (teacher_id None = koi teacher assign nahi, YA teacher delete ho
        # gaya). Pehle yahan "\u2014" (dash) aata tha -> confusing aur #1 bar (30% share) kha jaata tha.
        # Ab channel ka naam dikhao (zyada useful: ye kis channel ki videos hain), warna "Unassigned".
        ch = (getattr(t, "channel_name", "") or "").strip()
        return ch if ch else "Unassigned"

    def _vv(t):
        if compact:
            end = ends.get(t.id,int(t.yt_views or 0))
            return max(0,end-starts.get(t.id,0)) if period_start else end
        return _vt_task_period_views(db, t, period_start, period_end)

    # all-teacher leaderboard (comparison bar/pie) — collab team-wise buckets
    lb, lb_collab = {}, {}
    for t in vids_all:
        nm = _vname(t)
        lb[nm] = lb.get(nm, 0) + _vv(t)
        if nm.startswith("Collab"):
            lb_collab[nm] = _cnames(t)
    leaderboard = sorted(({"name": k, "views": v, "is_collab": k.startswith("Collab"),
                           "collab_names": lb_collab.get(k, [])}
                          for k, v in lb.items()),
                         key=lambda x: -x["views"])

    # scoped: teacher ki apni + collab-member wali videos (ya admin = sab)
    if compact:
        scoped_tasks = [t for t in candidates if teacher_id in _collab_all_ids(t)]
    elif teacher_id:
        from sqlalchemy import or_ as _orSc
        scoped_tasks = db.query(VideoTask).filter(
            VideoTask.cancelled.isnot(True),
            _orSc(VideoTask.teacher_id == teacher_id,
                  VideoTask.collab_teacher_ids.like("%" + str(teacher_id) + "%"))).all()
        scoped_tasks = [t for t in scoped_tasks
                        if (t.teacher_id == teacher_id or teacher_id in _collab_all_ids(t))]
    else:
        scoped_tasks = db.query(VideoTask).filter(VideoTask.cancelled.isnot(True)).all()
    vids = [t for t in scoped_tasks if (t.youtube_url or "")]
    # "Upload pending" = single-video tasks jinpe abhi YouTube link nahi — projects
    # (One Shot / Rapid Revision / project) yahan count NAHI hote, aur cancelled bhi nahi.
    pending = len([t for t in scoped_tasks
                   if t.status in ("assigned", "submitted")
                   and (t.kind or "normal") not in ("one_shot", "rapid_revision", "project")
                   and not (t.youtube_url or "")])
    per_video, per_teacher, total_views, highest = [], {}, 0, None
    pt_collab, by_type = {}, {}
    for t in vids:
        v = _vv(t)
        total_views += v
        nm = _vname(t)
        per_teacher[nm] = per_teacher.get(nm, 0) + v
        if nm.startswith("Collab"):
            pt_collab[nm] = _cnames(t)
        catk, catl = _vt_category(t)
        bt = by_type.setdefault(catk, {"key": catk, "label": catl, "views": 0, "count": 0})
        bt["views"] += v
        bt["count"] += 1
        item = {"id": t.id, "title": t.title or "", "teacher": nm, "views": v,
                "is_collab": bool(_collab_extra_ids(t)), "collab_names": _cnames(t),
                "url": t.youtube_url or "",
                "thumb": (("/api/vt-thumb/%d"%t.id if t.has_thumb else t.thumbnail_link or "")
                          if compact else (t.thumbnail_b64 or t.thumbnail_link or "")),
                "vtype": catk, "vtype_label": catl,
                "subject": t.subject or "", "kind": (t.kind or "normal"),
                "status": t.status or "", "primary": (tmap.get(t.teacher_id) or (getattr(t, "channel_name", "") or "").strip() or "Unassigned"),
                "at": t.yt_views_at.strftime("%d %b, %I:%M %p") if t.yt_views_at else ""}
        per_video.append(item)
        if highest is None or v > highest["views"]:
            highest = item
    per_video.sort(key=lambda x: -x["views"])
    by_teacher = sorted(({"name": k, "views": v, "is_collab": k.startswith("Collab"),
                          "collab_names": pt_collab.get(k, [])}
                         for k, v in per_teacher.items()),
                        key=lambda x: -x["views"])
    by_type_list = sorted(by_type.values(), key=lambda x: -x["views"])
    # backward-compat: sabhi collab teams ke naamon ka union
    _all_collab = sorted({n for names in list(lb_collab.values()) + list(pt_collab.values()) for n in names})
    return {"uploaded": len(vids), "pending": pending, "total_views": total_views,
            "highest": highest, "per_video": per_video,
            "by_teacher": by_teacher, "leaderboard": leaderboard,
            "by_type": by_type_list, "collab_names": _all_collab}


def _vt_video_series(db, task_id, dt_from=None, dt_to=None):
    from models import VideoViewSnapshot
    q = db.query(VideoViewSnapshot).filter(VideoViewSnapshot.task_id == task_id)
    if dt_from:
        q = q.filter(VideoViewSnapshot.captured_at >= dt_from)
    if dt_to:
        q = q.filter(VideoViewSnapshot.captured_at <= dt_to)
    rows = q.order_by(VideoViewSnapshot.captured_at.asc()).all()
    return [{"at": r.captured_at.strftime("%Y-%m-%d %H:%M"), "views": int(r.views or 0)}
            for r in rows]


@router.get("/admin/settings/youtube-key", dependencies=[Depends(_admin_section_guard)])
def vt_get_yt_key(db: Session = Depends(get_db), _=Depends(get_admin)):
    k = _yt_get_key(db)
    masked = ("\u2022" * max(0, len(k) - 4) + k[-4:]) if k else ""
    return {"set": bool(k), "masked": masked}


@router.post("/admin/settings/youtube-key", dependencies=[Depends(_admin_section_guard)])
def vt_set_yt_key(payload: dict = Body(...), db: Session = Depends(get_db), _=Depends(get_admin)):
    from models import AppSetting
    key = (payload.get("key") or "").strip()
    row = db.query(AppSetting).filter(AppSetting.key == "youtube_api_key").first()
    if not row:
        db.add(AppSetting(key="youtube_api_key", value=key))
    else:
        row.value = key
    db.commit()
    return {"ok": True, "set": bool(key)}


@router.post("/admin/video-tasks/{task_id}/youtube-link", dependencies=[Depends(_admin_section_guard)])
def vt_post_youtube_link(task_id: int, payload: dict = Body(...),
                         db: Session = Depends(get_db), _=Depends(get_admin)):
    from models import VideoViewSnapshot
    t = db.query(VideoTask).filter(VideoTask.id == task_id).first()
    if not t:
        raise HTTPException(404, "Task not found")
    url = (payload.get("youtube_url") or "").strip()
    if not url:
        t.youtube_url = ""; t.yt_video_id = ""; t.yt_views = None; t.yt_views_at = None
        db.commit()
        return {"ok": True, "cleared": True}
    vid = _yt_extract_id(url)
    if not vid:
        raise HTTPException(400, "Could not read a YouTube video id from that link")
    t.youtube_url = url
    t.yt_video_id = vid
    if t.status != "uploaded":
        t.status = "uploaded"
        if (getattr(t, "kind", "") or "") == "urgent" and t.deadline:
            t.on_time = (_now_ist() <= t.deadline)
        _hist_add(t, "uploaded", "YouTube link posted")
    got = _yt_fetch_views([vid], _yt_get_key(db))
    if vid in got:
        t.yt_views = got[vid]; t.yt_views_at = datetime.utcnow()
        db.add(VideoViewSnapshot(task_id=t.id, views=got[vid]))
    db.commit()
    return {"ok": True, "video_id": vid, "views": t.yt_views}


@router.post("/admin/video-tasks/refresh-views", dependencies=[Depends(_admin_section_guard)])
def vt_refresh_views(db: Session = Depends(get_db), _=Depends(get_admin)):
    from models import VideoViewSnapshot
    key = _yt_get_key(db)
    if not key:
        raise HTTPException(400, "Add a YouTube API key first (in Task Manager settings).")
    tasks = db.query(VideoTask).filter(VideoTask.yt_video_id != "",
                                       VideoTask.yt_video_id != None).all()
    idmap = {}
    for t in tasks:
        idmap.setdefault(t.yt_video_id, []).append(t)
    got = _yt_fetch_views(list(idmap.keys()), key)
    now = datetime.utcnow(); n = 0
    for vid, views in got.items():
        for t in idmap.get(vid, []):
            t.yt_views = views; t.yt_views_at = now
            db.add(VideoViewSnapshot(task_id=t.id, views=views)); n += 1
    db.commit()
    return {"ok": True, "updated": n, "fetched": len(got), "total": len(idmap)}


@router.post("/teacher/video-tasks/refresh-views")
def vt_teacher_refresh_views(db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    """Teacher apni videos ke live views khud refresh kar sake (admin ki stored key se).
    Har refresh ek snapshot add karta hai -> timeline graph banta hai."""
    from models import VideoViewSnapshot
    tp = _get_tp(current_user, db)
    key = _yt_get_key(db)
    if not key:
        raise HTTPException(400, "YouTube API key abhi admin ne set nahi ki hai.")
    tasks = db.query(VideoTask).filter(VideoTask.teacher_id == tp.id,
                                       VideoTask.yt_video_id != "",
                                       VideoTask.yt_video_id != None).all()
    idmap = {}
    for t in tasks:
        idmap.setdefault(t.yt_video_id, []).append(t)
    got = _yt_fetch_views(list(idmap.keys()), key)
    now = datetime.utcnow(); n = 0
    for vid, views in got.items():
        for t in idmap.get(vid, []):
            t.yt_views = views; t.yt_views_at = now
            db.add(VideoViewSnapshot(task_id=t.id, views=views)); n += 1
    db.commit()
    return {"ok": True, "updated": n, "total": len(idmap)}


@router.get("/admin/video-views", dependencies=[Depends(_admin_section_guard)])
def vt_admin_views(video_id: int = 0, range: str = "", frm: str = "", to: str = "",
                   db: Session = Depends(get_db), _=Depends(get_admin)):
    ps, pe = _vt_period_bounds(range, frm, to)
    st = _vt_views_stats(db, period_start=ps, period_end=pe)
    st["youtube_key_set"] = bool(_yt_get_key(db))
    st["range"] = range or "all"
    if video_id:
        st["series"] = _vt_video_series(db, video_id, _vt_parse_dt(frm), _vt_parse_dt(to))
    return st


@router.get("/teacher/video-views")
def vt_teacher_views(video_id: int = 0, range: str = "", frm: str = "", to: str = "",
                     db: Session = Depends(get_db), current_user=Depends(get_teacher), compact: bool = False):
    tid = db.query(TeacherProfile.id).filter(TeacherProfile.user_id==current_user.id).scalar()
    if not tid:
        raise HTTPException(404,"Teacher profile not found")
    if video_id:
        v = db.query(VideoTask.teacher_id,VideoTask.collab_teacher_ids).filter(
            VideoTask.id==video_id, VideoTask.cancelled.isnot(True)).first()
        if not v or tid not in _collab_all_ids(v):
            raise HTTPException(404,"Video not found")
        if compact:
            return {"series":_vt_video_series(db,video_id,_vt_parse_dt(frm),_vt_parse_dt(to))}
    ps, pe = _vt_period_bounds(range, frm, to)
    st = _vt_views_stats(db, teacher_id=tid, period_start=ps, period_end=pe, compact=compact)
    st["me"] = current_user.name
    st["range"] = range or "all"
    if video_id:
        st["series"] = _vt_video_series(db, video_id, _vt_parse_dt(frm), _vt_parse_dt(to))
    return st


# =============================================================
# TEACHER MONTHLY TARGETS vs VIDEO ASSIGNMENTS (production manager view)
# =============================================================
def _vt_targets_for(db, tp, dt0, dt1, *, prepared=None):
    """Ek teacher ke targets (pay config) + is mahine ke video assignments
    (assigned/done/pending) + per-subject. KOI AMOUNT nahi — sirf targets/counts."""
    from teacher_routes import get_pay_config
    from models import User as _U
    _DEF = {"tests": "Weekly Tests", "videos": "Videos (One Shot/Revision)",
            "live": "YouTube Live", "shorts": "Shorts"}
    if prepared is None:
        u = db.query(_U.name).filter(_U.id == tp.user_id).first()
        try:
            cfg = get_pay_config(db, tp.id)
        except Exception:
            cfg = None
    else:
        u, cfg, tasks = prepared
    labels = (getattr(cfg, "target_labels", None) or {}) if cfg else {}

    def _lab(k):
        return (str(labels.get(k) or "").strip() or _DEF[k])

    tgt = {k: int(getattr(cfg, k + "_target", 0) or 0) for k in ("tests", "videos", "live", "shorts")} \
        if cfg else {"tests": 0, "videos": 0, "live": 0, "shorts": 0}

    if prepared is None:
        from sqlalchemy import or_ as _orVT
        v = VideoTask
        _cand = db.query(v.teacher_id, v.collab_teacher_ids, v.status, v.kind, v.subject, v.video_type,
                         v.streaming, v.submitted_at).filter(
            _orVT(VideoTask.teacher_id == tp.id,
                  VideoTask.collab_teacher_ids.like("%" + str(tp.id) + "%")),
            VideoTask.created_at >= dt0, VideoTask.created_at < dt1,
            VideoTask.proposal_ok != "pending",
            VideoTask.status != "rejected").all()
        # collab: primary YA collab-member dono ke liye task count (Vicky: sabhi collab done)
        tasks = [t for t in _cand if (t.teacher_id == tp.id or tp.id in _collab_all_ids(t))]

    cats = {"videos": {"assigned": 0, "done": 0, "verify": 0},
            "shorts": {"assigned": 0, "done": 0, "verify": 0},
            "live":   {"assigned": 0, "done": 0, "verify": 0}}
    bysub = {}
    for t in tasks:
        kind = (t.kind or "normal")
        sub = t.subject or "General"
        if kind in ("one_shot", "rapid_revision", "project"):
            continue   # projects "Project" component me count hote hain — videos me nahi
            chs = db.query(VideoTaskChapter).filter(VideoTaskChapter.task_id == t.id).all()
            if not chs:
                cats["videos"]["assigned"] += 1
                bysub.setdefault(sub, {"assigned": 0, "done": 0})
                bysub[sub]["assigned"] += 1
                continue
            for ch in chs:
                cats["videos"]["assigned"] += 1
                has_link = bool((ch.link or "").strip()) or bool(ch.submitted_at)
                vint = (getattr(ch, "vintage", "") or "")
                done = has_link and vint == "new"      # sirf NEW verified video count hoti hai
                if done:
                    cats["videos"]["done"] += 1
                elif has_link and vint == "":
                    cats["videos"]["verify"] += 1       # link hai par admin ne verify nahi kiya
                bysub.setdefault(sub, {"assigned": 0, "done": 0})
                bysub[sub]["assigned"] += 1
                if done:
                    bysub[sub]["done"] += 1
            continue
        vt = (t.video_type or "").lower()
        if "short" in vt:
            cat = "shorts"
        elif "live" in vt or (getattr(t, "streaming", "") or "") == "live":
            cat = "live"
        else:
            cat = "videos"
        cats[cat]["assigned"] += 1
        has_link = bool(t.submitted_at) or t.status == "uploaded"
        done = has_link            # normal videos: submit = done (New/Old check One Shot/Revision pe)
        if done:
            cats[cat]["done"] += 1
        if cat == "videos":
            bysub.setdefault(sub, {"assigned": 0, "done": 0})
            bysub[sub]["assigned"] += 1
            if done:
                bysub[sub]["done"] += 1

    rows = []
    for k in ("videos", "shorts", "live", "tests"):
        c = cats.get(k, {"assigned": 0, "done": 0, "verify": 0})
        rows.append({"key": k, "label": _lab(k), "target": tgt[k],
                     "assigned": c["assigned"], "done": c["done"],
                     "verify": c.get("verify", 0),
                     "pending": max(0, c["assigned"] - c["done"])})
    for c in (getattr(cfg, "custom_targets", None) or [] if cfg else []):
        if isinstance(c, dict) and str(c.get("name") or "").strip():
            rows.append({"key": "custom", "label": str(c.get("name"))[:60],
                         "target": int(c.get("count") or 0),
                         "assigned": 0, "done": 0, "pending": 0, "custom": True})

    subs = getattr(tp, "subjects", None) or []
    return {
        "teacher_id": tp.id, "name": (u.name if u else "Teacher #%d" % tp.id),
        "subjects": subs, "multi": len(subs) > 1, "rows": rows, "has_tasks": bool(tasks),
        "by_subject": [{"subject": s, "assigned": v["assigned"], "done": v["done"],
                        "pending": max(0, v["assigned"] - v["done"]),
                        "target": tgt["videos"]}
                       for s, v in sorted(bysub.items())],
    }


@router.get("/admin/teacher-targets", dependencies=[Depends(_admin_section_guard)])
def vt_teacher_targets(month: str = "", db: Session = Depends(get_db), _=Depends(get_admin)):
    """Sabhi teachers ke monthly targets + assignments (production manager view). Koi amount nahi."""
    from teacher_routes import _month_range
    start, end = _month_range(month)
    dt0 = datetime(start.year, start.month, start.day)
    dt1 = datetime(end.year, end.month, end.day)
    out = []
    for tp in db.query(TeacherProfile).all():
        row = _vt_targets_for(db, tp, dt0, dt1)
        if any(r["target"] > 0 for r in row["rows"]) or row["has_tasks"]:
            out.append(row)
    out.sort(key=lambda x: x["name"].lower())
    return {"month": "%04d-%02d" % (start.year, start.month), "teachers": out}


@router.get("/teacher/my-targets")
def vt_my_targets(month: str = "", db: Session = Depends(get_db), current_user=Depends(get_teacher)):
    """Teacher apne monthly targets + progress dekhe (My Tasks me). Koi amount nahi."""
    from teacher_routes import _month_range
    from teacher_routes import get_pay_config
    tp = db.query(TeacherProfile.id,TeacherProfile.subjects).filter(TeacherProfile.user_id==current_user.id).first()
    if not tp:
        raise HTTPException(404, "Teacher profile not found")
    start, end = _month_range(month)
    dt0 = datetime(start.year, start.month, start.day)
    dt1 = datetime(end.year, end.month, end.day)
    try:
        cfg = get_pay_config(db,tp.id)
    except Exception:
        cfg = None
    v = VideoTask
    candidates = db.query(v.teacher_id,v.collab_teacher_ids,v.status,v.kind,v.subject,v.video_type,
                          v.streaming,v.submitted_at).filter(
        or_(v.teacher_id==tp.id,v.collab_teacher_ids.like("%"+str(tp.id)+"%")),
        v.created_at>=dt0,v.created_at<dt1,v.proposal_ok!="pending",v.status!="rejected",v.cancelled.isnot(True))
    tasks = [t for t in candidates if tp.id in _collab_all_ids(t)]
    row = _vt_targets_for(db, tp, dt0, dt1, prepared=(current_user,cfg,tasks))
    return {"month": "%04d-%02d" % (start.year, start.month), "me": row}


# =============================================================
# NEW / OLD video verification (target integrity)
# =============================================================
@router.post("/admin/video-chapters/{cid}/vintage", dependencies=[Depends(_admin_section_guard)])
def vt_set_chapter_vintage(cid: int, payload: dict, db: Session = Depends(get_db), _=Depends(get_admin)):
    """Admin ek chapter ki video ko NEW ya OLD mark kare. Sirf NEW target me count hoti hai."""
    v = (payload or {}).get("vintage", "")
    if v not in ("new", "old", ""):
        raise HTTPException(status_code=400, detail="vintage new/old hona chahiye")
    ch = db.query(VideoTaskChapter).filter(VideoTaskChapter.id == cid).first()
    if not ch:
        raise HTTPException(status_code=404, detail="Chapter not found")
    ch.vintage = v
    db.commit()
    return {"ok": True, "id": cid, "vintage": v}


@router.post("/admin/video-tasks/{tid}/vintage", dependencies=[Depends(_admin_section_guard)])
def vt_set_task_vintage(tid: int, payload: dict, db: Session = Depends(get_db), _=Depends(get_admin)):
    v = (payload or {}).get("vintage", "")
    if v not in ("new", "old", ""):
        raise HTTPException(status_code=400, detail="vintage new/old hona chahiye")
    t = db.query(VideoTask).filter(VideoTask.id == tid).first()
    if not t:
        raise HTTPException(status_code=404, detail="Task not found")
    t.vintage = v
    db.commit()
    return {"ok": True, "id": tid, "vintage": v}
