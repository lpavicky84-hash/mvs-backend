"""
Public shareable MCQ tests — Google-Form style.
A teacher turns ON a public link for an MCQ test; anyone with the link (guest, no portal
login) fills a short detail form, takes the test, and gets an instant premium result.

Privacy split:
- ALL personal details (phone, email, city, NIOS ref, custom fields) live here + are visible
  ONLY to the admin tracker. The teacher sees just name + score.
- The public GET NEVER returns correct answers / explanations (no answer leak before submit).
- Name + phone are always required; one submission per phone per exam (open-link abuse guard).
- Guests live in public_exam_attempts only — never touch real portal StudentProfiles.
"""
import re as _re
import json as _json
from datetime import datetime as _dt, timedelta as _td
from fastapi import APIRouter, Depends, HTTPException, Body, Request
from sqlalchemy.orm import Session

from database import get_db
from models import Exam, ExamQuestion, PublicExamAttempt, PublicExamSession
import grading
import hashlib
import secrets
import math
from fastapi import Response
import exam_policy as _ep

router = APIRouter(prefix="/api/public", tags=["public"])

# predefined guest fields (name + phone are ALWAYS required, not listed here)
PUBLIC_FIELD_LABELS = {
    "email": "Email",
    "class": "Class / Course",
    "city": "City",
    "nios_ref": "NIOS Reference Number",
}
_KNOWN_KEYS = set(PUBLIC_FIELD_LABELS.keys())


def public_fields_cfg(ex):
    """Return the ordered list of guest fields as rich dicts:
    {key, label, type('text'|'select'), options[], required}.
    Prefers the JSON public_field_config; falls back to the legacy public_fields CSV
    (where 'class' becomes a dropdown with sensible defaults)."""
    raw = (getattr(ex, "public_field_config", "") or "").strip()
    if raw:
        try:
            data = _json.loads(raw)
            flds = data.get("fields") if isinstance(data, dict) else data
            out = []
            for f in (flds or []):
                if not isinstance(f, dict):
                    continue
                k = str(f.get("key") or "").strip()
                if not k:
                    continue
                lbl = (str(f.get("label") or "").strip()
                       or PUBLIC_FIELD_LABELS.get(k, k))
                typ = "select" if (f.get("type") in ("select", "dropdown")) else "text"
                opts = ([str(o).strip() for o in (f.get("options") or []) if str(o).strip()]
                        if typ == "select" else [])
                req = bool(f.get("required", True))
                out.append({"key": k, "label": lbl, "type": typ,
                            "options": opts, "required": req})
            if out:
                return out
        except Exception:
            pass
    # ---- legacy fallback: CSV of known keys ----
    keys = [k.strip() for k in (getattr(ex, "public_fields", "") or "").split(",") if k.strip()]
    out = []
    for k in keys:
        if k not in PUBLIC_FIELD_LABELS:
            continue
        if k == "class":
            out.append({"key": "class", "label": PUBLIC_FIELD_LABELS["class"],
                        "type": "select", "options": ["Class 10", "Class 12"], "required": True})
        else:
            out.append({"key": k, "label": PUBLIC_FIELD_LABELS[k],
                        "type": "text", "options": [], "required": True})
    return out


def _ist_now():
    """Current wall-clock time in IST. scheduled_at is stored as naive IST (the time the
    teacher typed), and all MVS users are in India, so we compare against IST now."""
    return _dt.utcnow() + _td(hours=5, minutes=30)


def _window_close_at(ex):
    """Scheduled public test ka submission window close time = scheduled_at + duration.
    Unscheduled tests have no fixed window. A scheduled test defaults to 60 minutes."""
    sched = getattr(ex, "scheduled_at", None)
    dur = int(getattr(ex, "duration_min", 0) or (60 if sched else 0))
    if sched is None or dur <= 0:
        return None
    return sched + _td(minutes=dur)


def _window_closed(ex):
    """Scheduled test ka time (scheduled_at + duration) khatam ho gaya? (window band)."""
    close_at = _window_close_at(ex)
    return (close_at is not None and _ist_now() >= close_at)


#: har integrity-violation par ranking me itne marks ki penalty (sirf ORDER ke liye; dikhne
#: wale ACTUAL marks nahi badalte). Isse jis bachche ne imaandari se diya wo rule-todne wale
#: se upar aata hai — tie par ya 1-2 marks ke chhote fark par bhi. Integrity OFF tha to
#: violations=0 -> koi asar nahi (pure score ranking).
_RANK_VIOLATION_PENALTY = 2.0


def _integrity_rank_key(total_awarded, violations, created_at, row_id):
    """Shared ranking key (public + regular tests) — effective score desc, fewer violations
    first, earlier submission first, stable id."""
    v = int(violations or 0)
    eff = float(total_awarded or 0) - min(v, 25) * _RANK_VIOLATION_PENALTY
    ct = created_at or _dt(1970, 1, 1)
    return (-eff, v, ct, int(row_id or 0))


def _rank_rows(db, exam_id):
    """All attempts for an exam, ranked by INTEGRITY-AWARE effective score (see
    _integrity_rank_key): honest students rank above rule-breakers on a tie or a small gap.
    Displayed marks stay the ACTUAL score; only the order accounts for integrity."""
    rows = (db.query(PublicExamAttempt)
            .filter(PublicExamAttempt.exam_id == exam_id).all())
    rows.sort(key=lambda r: _integrity_rank_key(
        r.total_awarded, getattr(r, "violations", 0), r.created_at, r.id))
    return rows


def _exam_by_token(db, token, lock=False):
    token = (token or "").strip()
    if not token:
        raise HTTPException(404, "This test link is not available.")
    q = db.query(Exam).filter(Exam.public_token == token, Exam.archive_gen_id.is_(None))
    ex = (q.with_for_update() if lock else q).first()
    if not ex or not bool(getattr(ex, "public_enabled", False)) or not ex.is_active:
        raise HTTPException(404, "This test link is not available.")
    if (ex.test_type or "") != "mcq":
        raise HTTPException(400, "This test is not available through a public link.")
    ex._boards = _ep.is_boards(db, ex)
    if ex._boards and (not ex.scheduled_at or not ex.duration_min or ex.duration_min <= 0):
        raise HTTPException(409, "Your teacher needs to update this schedule.")
    return ex


def _timing(ex, now):
    due = _ep.due(ex) if ex._boards else _window_close_at(ex)
    return {"schedule_mode": "boards" if ex._boards else "competitive",
            "due_at": due.isoformat() if due else None,
            "due_ms": _ep.ms(due) if due else None,
            "server_ms": _ep.ms(now),
            "late_seconds": _ep.delay(ex, now) if ex._boards else 0}


def _owner(ex, request, sess=None):
    """A phone number alone never releases a Boards attempt, draft or answer key."""
    if not ex._boards:
        return None
    key = request.cookies.get("et_boards_" + str(ex.id), "") if request else ""
    if not _re.fullmatch(r"[a-zA-Z0-9_-]{43}", key):
        raise HTTPException(403, "Allow cookies and open the test again in your original browser.")
    digest = hashlib.sha256(key.encode("ascii")).hexdigest()
    if sess and not secrets.compare_digest((sess.details or {}).get("_et_browser", ""), digest):
        raise HTTPException(403, "Continue in the browser where you started this test.")
    return digest


def _public_marketing_payload(db):
    """Universal marketing config (banner + batches + joinable list). Fail-safe empty."""
    from models import PublicMarketing
    try:
        row = db.query(PublicMarketing).filter(PublicMarketing.id == 1).first()
        if not row or not row.enabled:
            return {"enabled": False, "banner": "", "batches": [], "join_batches": []}
        try:
            batches = _json.loads(row.batches or "[]")
        except Exception:
            batches = []
        try:
            jb = _json.loads(row.join_batches or "[]")
        except Exception:
            jb = []
        return {"enabled": True, "banner": row.banner or "",
                "batches": batches if isinstance(batches, list) else [],
                "join_batches": jb if isinstance(jb, list) else []}
    except Exception:
        return {"enabled": False, "banner": "", "batches": [], "join_batches": []}


@router.post("/exam/{token}/batch-click")
def public_test_batch_click(token: str, payload: dict = Body(...), request: Request = None,
                            db: Session = Depends(get_db)):
    """Non-joined student ne marketing batch card par click kiya — admin tracker ke liye log."""
    from models import PublicTestClick
    ex = _exam_by_token(db, token)
    title = (payload.get("title") or "")[:200]
    phone = _re.sub(r"[^0-9]", "", str(payload.get("phone") or ""))[-10:]
    name = (payload.get("name") or "")[:160]
    scls = (payload.get("class") or "")[:60]
    ip = ""
    try:
        ip = (request.client.host if request and request.client else "")
    except Exception:
        ip = ""
    try:
        db.add(PublicTestClick(exam_id=ex.id, test_title=(ex.title or "")[:200], batch_title=title,
                               name=name, phone=phone, student_class=scls, ip=ip))
        db.commit()
    except Exception:
        db.rollback()
    return {"ok": True}


@router.get("/exam/{token}")
def public_get_exam(token: str, request: Request, response: Response, db: Session = Depends(get_db)):
    """Guest view of the test — questions + options ONLY (no correct answers).
    Also bumps the open/view counter for the admin tracker."""
    ex = _exam_by_token(db, token)
    response.headers["Cache-Control"] = "private, no-store"
    if ex._boards:
        name = "et_boards_" + str(ex.id)
        if not _re.fullmatch(r"[a-zA-Z0-9_-]{43}", request.cookies.get(name, "")):
            response.set_cookie(name, secrets.token_urlsafe(32), httponly=True, samesite="lax",
                                secure=request.url.scheme == "https", path="/api/public/exam",
                                max_age=365*86400)
    # view counter (link opened) — best-effort, never blocks the page
    try:
        ex.public_views = (int(getattr(ex, "public_views", 0) or 0)) + 1
        db.commit()
    except Exception:
        db.rollback()
    sched = getattr(ex, "scheduled_at", None)
    _mode = (getattr(ex, "exam_mode", None) or "NORMAL").strip().upper()
    meta = {"id": ex.id, "title": ex.title, "subject": ex.subject, "medium": ex.medium,
            "duration_min": ex.duration_min or (60 if ex.scheduled_at else 0), "total_marks": ex.total_marks,
            "teacher_name": ex.teacher_name, "fields": public_fields_cfg(ex),
            "scheduled_at": sched.isoformat() if sched else None,
            # Competitive scoring info (frontend: negative-marking notice + correct "out of")
            "exam_mode": _mode,
            "mark_correct": float(getattr(ex, "mark_correct", 1.0) or 0),
            "mark_wrong": float(getattr(ex, "mark_wrong", 0.0) or 0),
            "mark_unanswered": float(getattr(ex, "mark_unanswered", 0.0) or 0),
            "integrity": _integrity_cfg(ex)}
    meta.update(_timing(ex, _ist_now()))
    # universal marketing (banner + batch offers) + joinable batch list — sabhi public tests par
    mk = _public_marketing_payload(db)
    meta["join_batches"] = mk["join_batches"]
    meta["marketing"] = {"enabled": mk["enabled"], "banner": mk["banner"], "batches": mk["batches"]}
    # SCHEDULED TEST: before the start time, show only the countdown + details — never the
    # questions (so the paper can't be read early). Opens automatically at the scheduled time.
    if sched is not None:
        now = _ist_now()
        if now < sched:
            qn = db.query(ExamQuestion).filter(ExamQuestion.exam_id == ex.id).count()
            if _mode == "COMPETITIVE":
                meta["total_marks"] = round(qn * meta["mark_correct"], 2)
            meta.update({"not_started": True,
                         "seconds_to_start": max(1, math.ceil((sched - now).total_seconds())),
                         "question_count": qn, "questions": []})
            return meta
        # WINDOW CLOSED: scheduled_at + duration ke baad test band — naye students ko paper nahi
        close_at = _window_close_at(ex)
        if not ex._boards and close_at is not None and now >= close_at:
            qn = db.query(ExamQuestion).filter(ExamQuestion.exam_id == ex.id).count()
            if _mode == "COMPETITIVE":
                meta["total_marks"] = round(qn * meta["mark_correct"], 2)
            meta.update({"closed": True, "closed_at": close_at.isoformat(),
                         "question_count": qn, "questions": []})
            return meta
    qs = (db.query(ExamQuestion)
          .filter(ExamQuestion.exam_id == ex.id)
          .order_by(ExamQuestion.q_no).all())
    questions = [{
        "q_no": q.q_no, "question_text": q.question_text,
        "question_text_hi": q.question_text_hi,
        "options": q.options or [], "options_hi": q.options_hi,
        "max_marks": q.max_marks, "image_b64": q.image_b64,
        "alt_image_b64": getattr(q, "alt_image_b64", None),
    } for q in qs]
    if _mode == "COMPETITIVE":
        meta["total_marks"] = round(len(questions) * meta["mark_correct"], 2)
    meta.update({"not_started": False, "question_count": len(questions), "questions": questions})
    return meta


def _validate_details(ex, details):
    """name + phone + har required field validate karo; custom fields `extra` me collect.
    Submit aur Start dono isi se validate karte hain (ek hi jagah logic)."""
    details = details or {}
    name = (str(details.get("name") or "")).strip()
    phone = _re.sub(r"[^0-9]", "", str(details.get("phone") or ""))
    if not name:
        raise HTTPException(400, "Please enter your name.")
    if not 10 <= len(phone) <= 20:
        raise HTTPException(400, "Please enter a valid 10-digit phone number.")
    extra = {}
    for f in public_fields_cfg(ex):
        v = str(details.get(f["key"]) or "").strip()
        if f["required"] and not v:
            raise HTTPException(400, "Please fill: %s" % f["label"])
        if f["key"] not in _KNOWN_KEYS and v:
            extra[f["key"]] = {"label": f["label"], "value": v}
    return name, phone, extra


def _get_session(db, exam_id, phone):
    return (db.query(PublicExamSession)
            .filter(PublicExamSession.exam_id == exam_id,
                    PublicExamSession.phone == phone).with_for_update().first())


def _create_attempt(db, ex, name, phone, details, ans, ip=None,
                    violations=0, integrity_log=None, received=None):
    """Grade only actual selected answers. The caller commits attempt + session together."""
    details = details or {}
    ans = ans or {}
    extra = {}
    for f in public_fields_cfg(ex):
        v = str(details.get(f["key"]) or "").strip()
        if f["key"] not in _KNOWN_KEYS and v:
            extra[f["key"]] = {"label": f["label"], "value": v}
    # "Are you joined our online batch?" (fixed marketing field) -> extra me store
    _joined = str(details.get("joined") or "").strip().lower()
    if _joined in ("yes", "no"):
        extra["_joined"] = {"label": "Joined our batch?", "value": ("Yes" if _joined == "yes" else "No")}
        if _joined == "yes":
            _jb = str(details.get("joined_batch") or "").strip()
            if _jb:
                extra["_joined_batch"] = {"label": "Joined batch", "value": _jb[:160]}
    qs = (db.query(ExamQuestion)
          .filter(ExamQuestion.exam_id == ex.id)
          .order_by(ExamQuestion.q_no).all())
    _mode = (getattr(ex, "exam_mode", None) or "NORMAL").strip().upper()
    if not isinstance(ans, dict):
        raise HTTPException(422, "Invalid answers. Refresh the page.")
    ans = {str(q.q_no): ans[str(q.q_no)] for q in qs
           if isinstance(ans.get(str(q.q_no)), str) and ans[str(q.q_no)].strip()
           and (not q.options or ans[str(q.q_no)] in [str(o) for o in q.options])}
    if not ans:
        raise HTTPException(409, "No answers to submit. No score was recorded.")
    if ex._boards:
        extra["_et_timing"] = {"label": "Late by (seconds)",
                               "value": str(_ep.delay(ex, received or _ist_now()))}
    _results, tot = grading.score_objective(
        qs, ans, exam_mode=_mode,
        mark_correct=getattr(ex, "mark_correct", 1.0),
        mark_wrong=getattr(ex, "mark_wrong", 0.0),
        mark_unanswered=getattr(ex, "mark_unanswered", 0.0))
    out_of = (tot["total_possible"] if _mode == "COMPETITIVE" else (ex.total_marks or 0))
    viol = int(violations or 0)
    row = PublicExamAttempt(
        exam_id=ex.id, name=(name or "Student")[:160], phone=phone[:20],
        email=((str(details.get("email") or "")).strip()[:160] or None),
        class_course=((str(details.get("class") or "")).strip()[:120] or None),
        city=((str(details.get("city") or "")).strip()[:120] or None),
        nios_ref=((str(details.get("nios_ref") or "")).strip()[:60] or None),
        extra=(extra or None),
        mcq_answers=ans, total_awarded=tot["total_awarded"], total_marks=out_of,
        correct_count=tot["correct"], wrong_count=tot["wrong"],
        unanswered_count=tot["unanswered"], q_total=len(qs),
        violations=viol, flagged=bool(viol > 0), integrity_log=(integrity_log or None),
        ip=((ip or "")[:50]))
    db.add(row)
    db.flush()
    return row


def _ranking_state(ex):
    """Ranking kab dikhe — per-test ranking_mode ke hisaab se:
    - off    -> kabhi nahi (sirf marks).
    - manual -> tabhi jab teacher/admin ne DECLARE kiya ho (ranking_declared).
    - auto   -> pehle jaisa: non-scheduled live; scheduled test ka window close hone par."""
    mode = (getattr(ex, "ranking_mode", "") or "auto").strip().lower()
    if mode == "off":
        return {"visible": False, "mode": "off", "unlock_at": None, "seconds_to_unlock": 0}
    if mode == "manual":
        vis = bool(getattr(ex, "ranking_declared", False))
        return {"visible": vis, "mode": "manual", "unlock_at": None, "seconds_to_unlock": 0}
    sched = getattr(ex, "scheduled_at", None)
    if sched is None:
        return {"visible": True, "mode": "auto", "unlock_at": None, "seconds_to_unlock": 0}
    dur = int(getattr(ex, "duration_min", 0) or (60 if sched else 0))
    close = sched + _td(minutes=dur)
    now = _ist_now()
    vis = (now >= close)
    return {"visible": vis, "mode": "auto", "unlock_at": close,
            "seconds_to_unlock": (0 if vis else max(0, int((close - now).total_seconds())))}


def _leaderboard_payload(db, ex, my_phone=None, my_row=None):
    """Current ranking state + top 10 + my_rank. Har call pe fresh compute hota hai,
    isliye jaise-jaise students submit karein ranking live update hoti hai."""
    rk = _ranking_state(ex)
    if not rk["visible"]:
        total = db.query(PublicExamAttempt).filter(PublicExamAttempt.exam_id == ex.id).count()
        _off = (rk.get("mode") == "off")
        return {"ranking_visible": False, "ranking_pending": (not _off), "ranking_off": _off,
                "ranking_mode": rk.get("mode", "auto"),
                "ranking_at": (rk["unlock_at"].isoformat() if rk["unlock_at"] else None),
                "seconds_to_ranking": rk["seconds_to_unlock"],
                "leaderboard": [], "my_rank": None, "total_students": total}
    ranked = _rank_rows(db, ex.id)
    leaderboard = [{"rank": i + 1, "name": (r.name or "Student"),
                    "score": r.total_awarded, "total": r.total_marks,
                    "correct": r.correct_count}
                   for i, r in enumerate(ranked[:10])]
    my_rank = None
    if my_row is not None:
        my_rank = next((i + 1 for i, r in enumerate(ranked) if r.id == my_row.id), None)
    elif my_phone:
        mp = _re.sub(r"[^0-9]", "", str(my_phone))
        if len(mp) >= 10:
            my_rank = next((i + 1 for i, r in enumerate(ranked)
                            if _re.sub(r"[^0-9]", "", str(r.phone or "")) == mp), None)
    return {"ranking_visible": True, "ranking_pending": False, "ranking_at": None,
            "seconds_to_ranking": 0, "leaderboard": leaderboard,
            "my_rank": my_rank, "total_students": len(ranked)}


def _build_result(db, ex, row):
    """Public review opens on submission for Boards, at close for timed scheduled exams."""
    _mode = (getattr(ex, "exam_mode", None) or "NORMAL").strip().upper()
    ans = row.mcq_answers or {}
    qs = (db.query(ExamQuestion)
          .filter(ExamQuestion.exam_id == ex.id)
          .order_by(ExamQuestion.q_no).all())
    results, _tot = grading.score_objective(
        qs, ans, exam_mode=_mode,
        mark_correct=getattr(ex, "mark_correct", 1.0),
        mark_wrong=getattr(ex, "mark_wrong", 0.0),
        mark_unanswered=getattr(ex, "mark_unanswered", 0.0))
    _rmap = {r["q_no"]: r for r in results}
    review = [{
        "q_no": q.q_no, "question_text": q.question_text, "question_text_hi": q.question_text_hi,
        "options": q.options or [], "options_hi": q.options_hi,
        "your_answer": (ans.get(str(q.q_no), ans.get(q.q_no))),
        "correct_answer": q.correct_option, "explanation": q.explanation,
        "explanation_hi": getattr(q, "explanation_hi", None),
        "image_b64": getattr(q, "image_b64", None),
        "alt_image_b64": getattr(q, "alt_image_b64", None),
        "marks": (_rmap.get(q.q_no, {}).get("marks")),
        "status": (_rmap.get(q.q_no, {}).get("status")),
    } for q in qs]
    lb = _leaderboard_payload(db, ex, my_row=row)
    out = {"total_awarded": row.total_awarded, "total_marks": (row.total_marks or 0),
           "correct": row.correct_count,
           "wrong": int(getattr(row, "wrong_count", 0) or 0),
           "unanswered": int(getattr(row, "unanswered_count", 0) or 0),
           "q_total": row.q_total, "title": ex.title, "results": review,
           "exam_mode": _mode,
           "mark_correct": float(getattr(ex, "mark_correct", 1.0) or 0),
           "mark_wrong": float(getattr(ex, "mark_wrong", 0.0) or 0),
           "mark_unanswered": float(getattr(ex, "mark_unanswered", 0.0) or 0)}
    out.update(lb)
    out.update(_timing(ex, _ist_now()))
    if not ex._boards and out["due_ms"] and out["server_ms"] < out["due_ms"]:
        out["results"] = []
        out["review_pending"] = True
    out["late_seconds"] = int(((row.extra or {}).get("_et_timing") or {}).get("value", 0)) if ex._boards else 0
    return out


def _finalize_session(db, ex, sess, auto=False, ip=None):
    """Session ke saved answers se attempt bana ke session ko final mark karo
    (server-side auto-submit: time khatam / student reload pe)."""
    if ex._boards:
        raise HTTPException(409, "Use Submit Test to send this paper.")
    row = _create_attempt(db, ex, sess.name or "Student", sess.phone,
                          (sess.details or {}), (sess.answers or {}), ip=ip,
                          violations=int(getattr(sess, "violations", 0) or 0),
                          integrity_log=getattr(sess, "integrity_log", None))
    sess.submitted = True
    sess.auto_submitted = bool(auto)
    sess.updated_at = _ist_now()
    db.commit()
    return row


def _client_ip(request):
    return ((request.client.host if (request and request.client) else "") or "")


# ---------- Integrity / Secure mode (Phase 3) ----------
# Ek app-switch / exit = EK violation (client coalesce karta hai, server seq se dedup).
_VIOLATION_TYPES = {"VISIBILITY_HIDDEN", "WINDOW_BLUR", "FULLSCREEN_EXIT", "COPY_ATTEMPT",
                    "PASTE_ATTEMPT", "CONTEXT_MENU_ATTEMPT", "PRINT_SHORTCUT_ATTEMPT",
                    "PAGE_EXIT"}


def _integrity_cfg(ex):
    """Per-test integrity policy — server owns it. Mode se flags derive hote hain:
    OFF = kuch nahi; STANDARD = detect + warn + flag (auto-submit NAHI);
    STRICT = fullscreen + copy/paste/right-click block + max_violations ke baad auto-submit."""
    mode = (getattr(ex, "integrity_mode", None) or "OFF").strip().upper()
    if mode not in ("OFF", "STANDARD", "STRICT"):
        mode = "OFF"
    maxv = int(getattr(ex, "max_violations", 3) or 0)
    if maxv < 1:
        maxv = 3
    strict = (mode == "STRICT")
    on = (mode != "OFF")
    return {"mode": mode, "monitor": on, "warn": on,
            "require_fullscreen": strict, "max_violations": maxv,
            "auto_submit": strict and not getattr(ex, "_boards", False), "block_copy": strict, "block_paste": strict,
            "block_context": strict, "block_print": strict,
            # Randomization (independent of integrity mode — OFF hone par bhi shuffle ho sakta hai)
            "randomize_questions": bool(getattr(ex, "randomize_questions", False)),
            "randomize_options": bool(getattr(ex, "randomize_options", False))}


@router.post("/exam/{token}/start")
def public_start(token: str, payload: dict = Body(...), request: Request = None,
                 db: Session = Depends(get_db)):
    """Server-authoritative START: ek attempt session banata/resume karta hai, server `started_at`
    + `expires_at` store karta hai, aur server time + bacha hua time deta hai. Timer isi se chalta
    hai (localStorage se nahi), isliye reload/band karne pe time reset nahi hota."""
    ex = _exam_by_token(db, token, lock=True)
    now = _ist_now()
    if ex.scheduled_at and now < ex.scheduled_at:
        raise HTTPException(403, "This test has not started yet.")
    name, phone, _extra = _validate_details(ex, payload.get("details") or {})
    sess = _get_session(db, ex.id, phone)
    owner = _owner(ex, request, sess)
    existing = db.query(PublicExamAttempt).filter_by(exam_id=ex.id, phone=phone).first()
    if existing:
        if ex._boards and (not sess or not sess.submitted):
            raise HTTPException(403, "Return to the original browser to see your result.")
        return {"already": True, "result": _build_result(db, ex, existing)}
    if sess and sess.submitted:
        raise HTTPException(409, "This number has already submitted.")
    close_at = None if ex._boards else _window_close_at(ex)
    duration = int(ex.duration_min or (60 if ex.scheduled_at else 0))
    expired = close_at or (sess.expires_at if sess and not ex._boards else None)
    if expired and now >= expired:
        if sess and any(str(v or "").strip() for v in (sess.answers or {}).values()):
            row = _finalize_session(db, ex, sess, auto=True, ip=_client_ip(request))
            return {"already": True, "result": _build_result(db, ex, row)}
        if close_at:
            return {"closed": True, "closed_at": close_at.isoformat()}
        # A stale untouched unscheduled session must never create a zero or a stuck timer.
        if sess:
            sess.started_at, sess.answers, sess.duration_min = now, {}, duration
            sess.expires_at = now + _td(minutes=duration) if duration > 0 else None
    if sess is None:
        details = dict(payload.get("details") or {})
        details.pop("_et_browser", None)
        if owner:
            details["_et_browser"] = owner
        sess = PublicExamSession(exam_id=ex.id, phone=phone, name=name[:160],
            details=details, started_at=now, duration_min=duration,
            expires_at=None if ex._boards else (close_at or
                (now + _td(minutes=duration) if duration > 0 else None)),
            answers={}, submitted=False)
        db.add(sess)
    elif ex._boards or close_at:
        sess.expires_at = close_at
    db.flush()
    out = _session_time(ex, sess, _ist_now())
    out.update({"already": False, "session_id": sess.id,
                "started_at": sess.started_at.isoformat() if sess.started_at else None,
                "expires_at": sess.expires_at.isoformat() if sess.expires_at else None,
                "duration_min": sess.duration_min, "saved_answers": (sess.answers or {}),
                "integrity": _integrity_cfg(ex),
                "violations": int(sess.violations or 0)})
    db.commit()
    return out


def _session_time(ex, sess, now):
    out = _timing(ex, now)
    end = _ep.due(ex) if ex._boards else (_window_close_at(ex) or sess.expires_at)
    out.update({"server_now": now.isoformat(),
                "seconds_left": max(0, math.ceil((end-now).total_seconds())) if end else None,
                "expired": bool(not ex._boards and end and now >= end),
                "session_key": str(sess.id) + "-" + sess.started_at.isoformat(timespec="seconds")})
    return out


def _active_guest(db, ex, phone, request, payload):
    if ex.scheduled_at and _ist_now() < ex.scheduled_at:
        raise HTTPException(403, "This test has not started yet.")
    sess = _get_session(db, ex.id, phone)
    if not sess:
        raise HTTPException(409, "Start this test first.")
    _owner(ex, request, sess)
    if payload.get("session_key") and _session_time(ex, sess, _ist_now())["session_key"] != payload["session_key"]:
        raise HTTPException(409, "Reopen the current attempt.")
    return sess


@router.post("/exam/{token}/save")
def public_save(token: str, payload: dict = Body(...), request: Request = None, db: Session = Depends(get_db)):
    """Autosave + heartbeat: answers server pe save (refresh pe wapas), aur server ka
    bacha hua time + expired flag wapas. Ek hi writer (phone) hai to last-write-wins safe hai."""
    ex = _exam_by_token(db, token)
    phone = _re.sub(r"[^0-9]", "", str((payload.get("phone")) or ""))
    sess = _active_guest(db, ex, phone, request, payload)
    if sess.submitted:
        return {"ok": False}
    now = _ist_now()
    out = _session_time(ex, sess, now)
    ans = payload.get("mcq_answers")
    if not out["expired"] and isinstance(ans, dict) and ans:
        sess.answers = ans
        sess.updated_at = now
        db.commit()
    return dict(out, ok=True)


@router.post("/exam/{token}/event")
def public_event(token: str, payload: dict = Body(...), request: Request = None, db: Session = Depends(get_db)):
    """Integrity event report (tab-switch, fullscreen exit, copy/paste, etc.).
    Client ek app-switch ko EK event me coalesce karta hai; server seq se dedup karta hai
    aur violation count badhata hai. STRICT me limit par pahunchte hi limit_reached=True
    (client auto-submit karega). Server policy ka maalik hai."""
    ex = _exam_by_token(db, token)
    cfg = _integrity_cfg(ex)
    phone = _re.sub(r"[^0-9]", "", str((payload.get("phone")) or ""))
    sess = _active_guest(db, ex, phone, request, payload)
    if not sess or sess.submitted or cfg["mode"] == "OFF":
        return {"ok": False, "violations": (int(getattr(sess, "violations", 0) or 0) if sess else 0),
                "limit_reached": False}
    etype = str(payload.get("type") or "").strip().upper()[:40]
    seq = payload.get("seq")
    now = _ist_now()
    log = list(getattr(sess, "integrity_log", None) or [])
    # dedup: same client seq already recorded? (network retry safety)
    if seq is not None and any(e.get("seq") == seq for e in log[-30:]):
        reached = (cfg["auto_submit"] and int(sess.violations or 0) >= cfg["max_violations"])
        return {"ok": True, "violations": int(sess.violations or 0),
                "max_violations": cfg["max_violations"], "limit_reached": bool(reached)}
    counted = etype in _VIOLATION_TYPES
    log.append({"type": (etype or "UNKNOWN"), "at": now.isoformat(),
                "seq": seq, "counted": bool(counted)})
    sess.integrity_log = log[-100:]
    if counted:
        sess.violations = int(sess.violations or 0) + 1
    sess.updated_at = now
    db.commit()
    reached = (cfg["auto_submit"] and cfg["max_violations"] > 0
               and int(sess.violations or 0) >= cfg["max_violations"])
    return {"ok": True, "violations": int(sess.violations or 0),
            "max_violations": cfg["max_violations"], "limit_reached": bool(reached)}


@router.get("/exam/{token}/myresult")
def public_myresult(token: str, request: Request, response: Response, phone: str = "", db: Session = Depends(get_db)):
    """Jis phone ne submit kiya hai uska result seedha do — taaki dubara aane par student ko
    form fill na karna pade, direct result page khule. Nahi mila to found:False."""
    ex = _exam_by_token(db, token)
    ph = _re.sub(r"[^0-9]", "", str(phone or ""))
    response.headers["Cache-Control"] = "private, no-store"
    if len(ph) < 10 or (ex.scheduled_at and _ist_now() < ex.scheduled_at):
        return {"found": False}
    if ex._boards:
        sess = _get_session(db, ex.id, ph)
        if not sess or not sess.submitted:
            return {"found": False}
        _owner(ex, request, sess)
    row = (db.query(PublicExamAttempt)
           .filter(PublicExamAttempt.exam_id == ex.id,
                   PublicExamAttempt.phone == ph).first())
    if not row:
        return {"found": False}
    return {"found": True, "result": _build_result(db, ex, row)}


@router.get("/exam/{token}/leaderboard")
def public_leaderboard(token: str, request: Request, phone: str = "", db: Session = Depends(get_db)):
    """Live ranking poll — result screen har ~20s ye call karke ranking refresh karti hai.
    Scheduled test me jab tak time khatam na ho, ranking_pending True rehta hai (ranking chhupi)."""
    ex = _exam_by_token(db, token)
    if ex._boards:
        sess = _active_guest(db, ex, _re.sub(r"[^0-9]", "", phone), request, {})
        if not sess.submitted:
            raise HTTPException(403, "Submit your paper first.")
    return _leaderboard_payload(db, ex, my_phone=phone)


@router.post("/exam/{token}/submit")
def public_submit(token: str, payload: dict = Body(...), request: Request = None,
                  db: Session = Depends(get_db)):
    ex = _exam_by_token(db, token, lock=True)
    name, phone, _extra = _validate_details(ex, payload.get("details") or {})
    sess = _active_guest(db, ex, phone, request, payload)
    existing = db.query(PublicExamAttempt).filter_by(exam_id=ex.id, phone=phone).first()
    if existing:
        if ex._boards and not sess.submitted:
            raise HTTPException(409, "Return to the original attempt.")
        return _build_result(db, ex, existing)
    if sess.submitted:
        raise HTTPException(409, "Already submitted.")
    now = _ist_now()
    expired = _session_time(ex, sess, now)["expired"]
    if ex._boards and payload.get("auto"):
        raise HTTPException(409, "Submit the paper yourself when you are ready.")
    if expired:
        # Only the last on-time snapshot can be evaluated after a strict deadline.
        if not (payload.get("auto") is True or payload.get("finalize_saved") is True):
            raise HTTPException(403, "Time has ended. Only previously saved answers can be graded.")
        row = _finalize_session(db, ex, sess, auto=True, ip=_client_ip(request))
    else:
        if payload.get("auto") and not (_integrity_cfg(ex)["auto_submit"]
                    and (sess.violations or 0) >= _integrity_cfg(ex)["max_violations"]):
            raise HTTPException(409, "Time remains. Continue your test.")
        row = _create_attempt(db, ex, sess.name, phone, sess.details,
                              payload.get("mcq_answers") or {}, ip=_client_ip(request),
                              violations=sess.violations, integrity_log=sess.integrity_log, received=now)
        sess.submitted = True
        sess.auto_submitted = bool(payload.get("auto"))
        sess.updated_at = now
        db.commit()
    return _build_result(db, ex, row)


# ============================= SCHOLARSHIP RESULT PORTAL =============================
@router.get("/scholarship/{token}")
def public_scholarship(token: str, db: Session = Depends(get_db)):
    """Public scholarship page ka data: declared status + selected list (name+batch, NO phone)
    + discount offers. Phone/personal data kabhi public nahi."""
    ex = _exam_by_token(db, token)
    import scholarship as SCH
    try:
        ex.public_views = (int(getattr(ex, "public_views", 0) or 0)) + 1
        db.commit()
    except Exception:
        db.rollback()
    declared = bool(getattr(ex, "scholarship_declared", False))
    try:
        disc = _json.loads(getattr(ex, "discount_batches", None) or "[]")
    except Exception:
        disc = []
    lst = SCH.public_list(db, ex.id) if declared else []
    return {"title": ex.title, "teacher_name": ex.teacher_name,
            "is_scholarship": (getattr(ex, "result_type", "") == "scholarship"),
            "declared": declared, "list": lst, "selected_count": len(lst),
            "discount_batches": disc if isinstance(disc, list) else [],
            "discount_banner": getattr(ex, "discount_banner", None) or ""}


@router.post("/scholarship/{token}/check")
def public_scholarship_check(token: str, payload: dict = Body(...), request: Request = None,
                             db: Session = Depends(get_db)):
    """Student phone (+name/class) se result check. Match SIRF phone se. Har check log hota hai."""
    ex = _exam_by_token(db, token)
    import scholarship as SCH
    from models import ScholarshipCheck
    if not bool(getattr(ex, "scholarship_declared", False)):
        raise HTTPException(409, "Result not declared yet.")
    name = (payload.get("name") or "").strip()[:150]
    phone = (payload.get("phone") or "").strip()
    sclass = (payload.get("class") or payload.get("student_class") or "").strip()[:50]
    if not SCH.norm_phone(phone):
        raise HTTPException(400, "Please enter a valid phone number.")
    m = SCH.match_phone(db, ex.id, phone)
    ip = ""
    try:
        ip = (request.client.host if request and request.client else "")
    except Exception:
        ip = ""
    try:
        db.add(ScholarshipCheck(exam_id=ex.id, name=name, phone=SCH.norm_phone(phone),
                                student_class=sclass, matched=bool(m),
                                matched_batch=(m.batch if m else ""), ip=ip))
        db.commit()
    except Exception:
        db.rollback()
    if m:
        return {"selected": True, "name": m.name or name, "batch": m.batch or ""}
    return {"selected": False, "name": name}


@router.post("/scholarship/{token}/click")
def public_scholarship_click(token: str, payload: dict = Body(...), request: Request = None,
                             db: Session = Depends(get_db)):
    """Non-selected student ne discount batch card par click kiya — admin tracker ke liye log."""
    import scholarship as SCH
    from models import ScholarshipBatchClick
    ex = _exam_by_token(db, token)
    title = (payload.get("title") or "")[:200]
    url = (payload.get("url") or "")[:800]
    phone = SCH.norm_phone(payload.get("phone") or "")
    ip = ""
    try:
        ip = (request.client.host if request and request.client else "")
    except Exception:
        ip = ""
    try:
        db.add(ScholarshipBatchClick(exam_id=ex.id, batch_title=title, batch_url=url, phone=phone, ip=ip))
        db.commit()
    except Exception:
        db.rollback()
    return {"ok": True}
