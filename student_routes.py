import exam_policy as _ep
from lecture_audience import clock_minutes, clock_label, clock_input, clock_display, clock_start, clock_sort, clock_excel
from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Form, Body, BackgroundTasks, Response
import base64
import re
from sqlalchemy.orm import Session, defer
from datetime import datetime, date, timedelta
from typing import List, Optional

from database import get_db
import lecture_audience as _audience
from security import get_student
import grading
from models import (
    User, StudentProfile, TeacherProfile, ClassEntry, ClassStatus,
    DPP, DPPSubmission, Test, TestSubmission, TestStatus,
    SubmissionStatus, Doubt, DoubtStatus, Notification, Timetable
    , Exam, ExamQuestion, ExamAttempt, ExamResult, ExamSession, ist_iso, ist_now, ist_today
)
from schemas import (

    DPPSubmissionCreate, DPPSubmissionOut,
    TestSubmissionCreate, TestSubmissionOut,
    DoubtCreate, DoubtOut,
    StudentDashboard
)

def _hsafe(_n):
    _n=(_n or "file")
    for a,b in (("\u2019","'"),("\u2018","'"),("\u201c",'"'),("\u201d",'"'),("\u2013","-"),("\u2014","-")):
        _n=_n.replace(a,b)
    return _n.encode("latin-1","ignore").decode("latin-1") or "file"


router = APIRouter(prefix="/api/student", tags=["Student"])


# ---- Onboarding flags in a SEPARATE table via RAW SQL (Base/ORM/create_all se bahar — taaki
# StudentProfile queries kabhi na tooten aur create_all crash na ho). Table guarded-create.
from sqlalchemy import text as _sqltext

def _sf_ensure(db):
    try:
        db.execute(_sqltext("CREATE TABLE IF NOT EXISTS student_flags ("
                            "student_id INT NOT NULL PRIMARY KEY, "
                            "setup_done TINYINT DEFAULT 0, forgot_pw TINYINT DEFAULT 0)"))
        db.commit()
    except Exception:
        try: db.rollback()
        except Exception: pass


def _sf_setup_done(db, sid):
    try:
        r = db.execute(_sqltext("SELECT setup_done FROM student_flags WHERE student_id=:i"), {"i": sid}).first()
        return bool(r and r[0])
    except Exception:
        return False


def _sf_set(db, sid, setup_done=None, forgot_pw=None):
    try:
        _sf_ensure(db)
        r = db.execute(_sqltext("SELECT setup_done, forgot_pw FROM student_flags WHERE student_id=:i"), {"i": sid}).first()
        cur_s = bool(r[0]) if r else False
        cur_f = bool(r[1]) if r else False
        new_s = cur_s if setup_done is None else bool(setup_done)
        new_f = cur_f if forgot_pw is None else bool(forgot_pw)
        if r:
            db.execute(_sqltext("UPDATE student_flags SET setup_done=:s, forgot_pw=:f WHERE student_id=:i"),
                       {"s": 1 if new_s else 0, "f": 1 if new_f else 0, "i": sid})
        else:
            db.execute(_sqltext("INSERT INTO student_flags (student_id, setup_done, forgot_pw) VALUES (:i,:s,:f)"),
                       {"i": sid, "s": 1 if new_s else 0, "f": 1 if new_f else 0})
        db.commit()
    except Exception:
        try: db.rollback()
        except Exception: pass


_BATCH_COLS_READY = False
def _ensure_batch_cols(db=None):
    """Ensure the batch_id columns exist before a query uses them. Uses a SEPARATE DB session
    for the DDL (so it never clashes with the request's transaction) and only marks itself
    done after verifying the columns are really there. Runs until it verifiably succeeds."""
    global _BATCH_COLS_READY
    if _BATCH_COLS_READY:
        return
    try:
        from database import SessionLocal as _SL
        from sqlalchemy import text as _t
        _d = _SL()
        try:
            for _tbl in ("materials", "dpp_packs", "exams"):
                for _st in ("ALTER TABLE %s ADD COLUMN batch_id INTEGER NULL" % _tbl,
                            "ALTER TABLE %s ADD COLUMN batch_id INTEGER" % _tbl):
                    try:
                        _d.execute(_t(_st)); _d.commit(); break
                    except Exception:
                        _d.rollback()
            for _st in ("ALTER TABLE timetable_entries ADD COLUMN youtube_link VARCHAR(300) NULL",
                        "ALTER TABLE timetable_entries ADD COLUMN youtube_link VARCHAR(300)"):
                try:
                    _d.execute(_t(_st)); _d.commit(); break
                except Exception:
                    _d.rollback()
            for _st in ("ALTER TABLE batches ADD COLUMN standalone TINYINT NULL",
                        "ALTER TABLE batches ADD COLUMN standalone BOOLEAN NULL",
                        "ALTER TABLE batches ADD COLUMN standalone TINYINT"):
                try:
                    _d.execute(_t(_st)); _d.commit(); break
                except Exception:
                    _d.rollback()
            for _st in ("ALTER TABLE batches ADD COLUMN report_mode VARCHAR(20) NULL",
                        "ALTER TABLE batches ADD COLUMN report_mode VARCHAR(20)"):
                try:
                    _d.execute(_t(_st)); _d.commit(); break
                except Exception:
                    _d.rollback()
            for _tbl in ("materials", "dpp_packs", "exams"):
                _d.execute(_t("SELECT batch_id FROM %s LIMIT 1" % _tbl))
            _d.commit()
            _BATCH_COLS_READY = True
        finally:
            _d.close()
    except Exception:
        pass


def _ensure_batch_columns_startup():
    """Guarantee the batch_id columns exist BEFORE any student query runs — no matter which
    files were deployed or in what import order. ORM models now include these columns, so a
    missing column would 500 every read. Idempotent and safe."""
    try:
        from database import SessionLocal as _SL
        from sqlalchemy import text as _t
        _db = _SL()
        try:
            for _tbl in ("materials", "dpp_packs", "exams"):
                for _st in ("ALTER TABLE %s ADD COLUMN batch_id INTEGER NULL" % _tbl,
                            "ALTER TABLE %s ADD COLUMN batch_id INTEGER" % _tbl):
                    try:
                        _db.execute(_t(_st)); _db.commit(); break
                    except Exception:
                        _db.rollback()
            for _st in ("ALTER TABLE timetable_entries ADD COLUMN youtube_link VARCHAR(300) NULL",
                        "ALTER TABLE timetable_entries ADD COLUMN youtube_link VARCHAR(300)"):
                try:
                    _db.execute(_t(_st)); _db.commit(); break
                except Exception:
                    _db.rollback()
            for _st in ("ALTER TABLE batches ADD COLUMN standalone TINYINT NULL",
                        "ALTER TABLE batches ADD COLUMN standalone BOOLEAN NULL",
                        "ALTER TABLE batches ADD COLUMN standalone TINYINT"):
                try:
                    _db.execute(_t(_st)); _db.commit(); break
                except Exception:
                    _db.rollback()
            for _st in ("ALTER TABLE batches ADD COLUMN report_mode VARCHAR(20) NULL",
                        "ALTER TABLE batches ADD COLUMN report_mode VARCHAR(20)"):
                try:
                    _db.execute(_t(_st)); _db.commit(); break
                except Exception:
                    _db.rollback()
        finally:
            _db.close()
    except Exception:
        pass


_ensure_batch_columns_startup()


def _profile_rank(db, sp):
    """Canonical profile chunne ke liye rank: sabse zyada enrollment, phir sabse zyade subjects,
    phir batch_id set, phir lowest id. Isse ek user ke multiple (duplicate) profiles me se HAMESHA
    wahi ek (sabse complete) chuna jaata hai — har device/session pe same."""
    try:
        from models import StudentBatch
        nb = db.query(StudentBatch).filter(StudentBatch.student_id == sp.id).count()
    except Exception:
        nb = 0
    nsubs = len(sp.subjects or [])
    return (nb, nsubs, 1 if getattr(sp, "batch_id", None) else 0, -(sp.id or 0))


def get_student_profile(user, db) -> StudentProfile:
    # BULLETPROOF: ek user ke ek se zyada StudentProfile ho sakte hain (agar DB me user_id ka UNIQUE
    # index missing tha to duplicate ban gaye). `.first()` bina ORDER ke har connection/session pe
    # ALAG row de deta tha -> isi wajah se EK hi student ko alag-alag device pe alag tests dikhte the
    # (22 / 10 / 7 / 3). Ab hamesha ek DETERMINISTIC canonical (sabse complete) profile chunte hain,
    # taaki har jagah bilkul same data dikhe. (Startup dedupe in duplicates ko merge bhi kar deta hai.)
    # Most student routes use profile metadata only. An explicit photo read
    # still loads the column lazily in the same request's session.
    rows = db.query(StudentProfile).options(defer(StudentProfile.photo_b64)).filter(
        StudentProfile.user_id == user.id).all()
    if not rows:
        raise HTTPException(status_code=404, detail="Student profile not found")
    if len(rows) == 1:
        return rows[0]
    return max(rows, key=lambda sp: _profile_rank(db, sp))


def dedupe_student_profiles(engine_override=None):
    """Ek user ke multiple StudentProfile rows ko EK canonical profile me merge karo: saara child data
    (enrollments, submissions, attempts, XP, doubts, flags...) canonical pe repoint, subjects union,
    duplicate profiles delete, aur user_id pe UNIQUE index laga do taaki aage se duplicate bane hi na.
    Fully idempotent + best-effort (koi step fail ho to baaki chalta rahe; get_student_profile ka
    canonical read waise bhi consistency guarantee karta hai)."""
    from sqlalchemy import text as _t
    from models import StudentBatch
    try:
        from database import engine as _eng, SessionLocal
    except Exception:
        return
    eng = engine_override or _eng
    # 1) kaun se user_ids ke multiple profiles hain?
    try:
        with eng.connect() as conn:
            dups = [r[0] for r in conn.execute(_t(
                "SELECT user_id FROM student_profiles WHERE user_id IS NOT NULL "
                "GROUP BY user_id HAVING COUNT(*) > 1")).fetchall()]
    except Exception:
        dups = []
    if dups:
        # 2) saari tables jinme 'student_id' column hai (dynamic -> koi table miss na ho). MySQL pe
        #    information_schema; warna ek known fallback list.
        try:
            with eng.connect() as conn:
                tables = [r[0] for r in conn.execute(_t(
                    "SELECT TABLE_NAME FROM information_schema.COLUMNS "
                    "WHERE TABLE_SCHEMA=DATABASE() AND COLUMN_NAME='student_id'")).fetchall()]
        except Exception:
            tables = []
        if not tables:
            tables = ["student_batches", "dpp_submissions", "test_submissions", "doubts",
                      "dpp_answers", "dpp_events", "dpp_chunks", "app_reviews", "chapter_plans",
                      "materials", "material_views", "exam_views", "exam_attempts",
                      "lecture_verifications", "student_stats", "activity_logs", "student_flags"]
        tables = [x for x in tables if x and x != "student_profiles"]
        for uid in dups:
            s = SessionLocal()
            try:
                rows = s.query(StudentProfile).filter(StudentProfile.user_id == uid).all()
                if len(rows) < 2:
                    continue
                canon = max(rows, key=lambda sp: _profile_rank(s, sp))
                dup_ids = [r.id for r in rows if r.id != canon.id]
                if not dup_ids:
                    continue
                # subjects union + khaali fields backfill (canonical ko sabse complete banao)
                subs = list(canon.subjects or [])
                for r in rows:
                    for x in (r.subjects or []):
                        if x not in subs:
                            subs.append(x)
                canon.subjects = subs
                for fld in ("batch_id", "class_name", "class_level", "medium", "batch_name",
                            "phone", "email", "nios_ref", "exam_session"):
                    if not getattr(canon, fld, None):
                        for r in rows:
                            v = getattr(r, fld, None)
                            if v:
                                try:
                                    setattr(canon, fld, v)
                                except Exception:
                                    pass
                                break
                s.commit()
                canon_id = canon.id
                inlist = ",".join(str(int(d)) for d in dup_ids)
                # child data repoint -> canonical (per-table best-effort; unique-conflict pe dup row drop)
                with eng.begin() as conn:
                    for tbl in tables:
                        try:
                            conn.execute(_t("UPDATE %s SET student_id=:c WHERE student_id IN (%s)"
                                            % (tbl, inlist)), {"c": canon_id})
                        except Exception:
                            try:
                                conn.execute(_t("DELETE FROM %s WHERE student_id IN (%s)"
                                                % (tbl, inlist)))
                            except Exception:
                                pass
                    try:
                        conn.execute(_t("DELETE FROM student_profiles WHERE id IN (%s)" % inlist))
                    except Exception:
                        pass
            except Exception:
                try:
                    s.rollback()
                except Exception:
                    pass
            finally:
                try:
                    s.close()
                except Exception:
                    pass
    # 3) UNIQUE index -> aage se duplicate profile ban hi na sake (dups hatne ke baad hi lagega)
    try:
        with eng.begin() as conn:
            conn.execute(_t("ALTER TABLE student_profiles ADD CONSTRAINT ux_sp_user_id UNIQUE (user_id)"))
    except Exception:
        pass


def _enrolled_batches_ordered(db, sp, *, enrolled=None, batch_map=None):
    """Student ke enrolled ACTIVE batches, DETERMINISTIC priority order me. Ranking:
    (1) sp.batch_id (admin-set current/primary batch) — AUTHORITATIVE, hamesha pehle;
    (2) jis batch ki session student ke exam_session se match kare (same-name sessions me sahi
        wala chune — e.g. 'Udaan Class 10' ka April 2027 vs October 2026);
    (3) non-expired; (4) primary; (5) id.
    Isse same-name do-session batch me student ko uski ASLI session wala batch milta hai, na ki
    purana name-matched enrollment (jiski wajah se April ka student October dekhta tha)."""
    from models import Batch, StudentBatch
    if enrolled is None:
        try:
            enrolled = db.query(StudentBatch.batch_id, StudentBatch.is_primary).filter(
                StudentBatch.student_id == sp.id).all()
        except Exception:
            enrolled = []
    enr = enrolled
    prim = {}
    order = []
    for e in enr:
        if e.batch_id not in prim:
            order.append(e.batch_id)
        prim[e.batch_id] = prim.get(e.batch_id, False) or bool(e.is_primary)
    # The admin-set primary batch (sp.batch_id) is authoritative — ALWAYS a candidate + primary.
    _pb = getattr(sp, "batch_id", None)
    if _pb and _pb not in prim:
        order.insert(0, _pb)
    if _pb:
        prim[_pb] = True
    if not order:
        return ([_pb] if _pb else [])
    if batch_map is not None:
        bmap = batch_map
    else:
        try:
            bmap = {b.id: b for b in db.query(Batch.id, Batch.session, Batch.end_date).filter(
                Batch.id.in_(order), Batch.active != False).all()}
        except Exception:
            bmap = {}
    today = ist_today()
    active_ids = [bid for bid in order if bid in bmap] or order
    # student ki exam_session ko batch-session label me badlo (apr2027 -> "April 2027")
    _ses = ""
    try:
        from admin_routes import _session_friendly as _sf
        _ses = (_sf(getattr(sp, "exam_session", "") or "") or "").strip().lower()
    except Exception:
        _ses = (getattr(sp, "exam_session", "") or "").strip().lower()
    def _rank(bid):
        b = bmap.get(bid)
        _end = getattr(b, "end_date", None) if b else None
        expired = 1 if (_end and _end < today) else 0
        bses = (getattr(b, "session", "") or "").strip().lower() if b else ""
        ses_match = 0 if (_ses and bses == _ses) else 1
        # SAFETY NET: profile batch (sp.batch_id) hamesha top — PAR jab uski session student ke
        # exam_session se saaf contradict kare (April student, October batch) to top priority chhin
        # jaati hai aur session-matching enrolled batch jeet jaata hai. Isse stale batch_id hone par
        # bhi student ko uski ASLI session wala batch dikhta hai.
        _contradicts = bool(_pb and bid == _pb and _ses and bses and bses != _ses)
        is_profile = 0 if (_pb and bid == _pb and not _contradicts) else 1
        return (is_profile, ses_match, expired, 0 if prim.get(bid) else 1, bid)
    active_ids.sort(key=_rank)
    return active_ids


def _student_active_batch(db, sp, ordered=None):
    """Ek hi DETERMINISTIC 'current' batch id (har device/session pe same). sp.active_batch_id agar
    valid enrolled hai to wahi, warna priority-order ka pehla. Per-request cached."""
    if hasattr(sp, "_active_batch_cached"):
        return sp._active_batch_cached
    if ordered is None:
        ordered = _enrolled_batches_ordered(db, sp)
    ab = getattr(sp, "active_batch_id", None)
    res = ab if (ab and ab in ordered) else (ordered[0] if ordered else None)
    try:
        sp._active_batch_cached = res
    except Exception:
        pass
    return res


def _resolve_student_batch(db, sp, requested):
    """Resolve a read without writing. A delayed GET for a previous batch must
    never undo a more recent explicit POST /active-batch."""
    try:
        req = int(requested or 0)
    except Exception:
        req = 0
    if not req:
        return _student_active_batch(db, sp)
    ordered = _enrolled_batches_ordered(db, sp)
    if req in ordered:
        return req
    return _student_active_batch(db, sp, ordered)


def _student_batch_ids(db, sp, only_batch_id=None):
    """The batch ids to scope a student's content to. Explicit batch (selector) -> sirf wahi. Warna
    EK hi DETERMINISTIC active batch (har device pe same) -> isi se 7/10/22 wala inconsistency khatam
    (pehle batch=0 pe SAARE enrolled batches ka union aata tha jo device-wise alag dikhta tha)."""
    if only_batch_id:
        try:
            oid = int(only_batch_id)
            if oid:
                return [oid]
        except Exception:
            pass
    ab = _student_active_batch(db, sp)
    if ab:
        return [ab]
    # koi enrollment nahi -> global/legacy (batch_id NULL) waala path
    return ([sp.batch_id] if getattr(sp, "batch_id", None) else [])


def _sibling_batch_ids(db, bids):
    """Duplicate batch records (bilkul same name + session) ko ek maano. Agar institute me
    'Lakshya Commerce — April 2027' do baar ban gaya ho (alag id), to student jis bhi record me
    enrolled hai, uske content ke saath dusre duplicate record ka content bhi dikhe — warna teacher
    ne jis duplicate ko DPP/test diya, usme enrolled na hone wale students ko kuch nahi dikhta.
    Koi duplicate na ho to ye no-op hai (vids == bids)."""
    try:
        if not bids:
            return bids
        from models import Batch
        # Never download every full-size batch banner to compare course names.
        allb = db.query(Batch.id, Batch.name, Batch.session).all()
        lbl = {b.id: ((b.name or "").strip().lower(), (getattr(b, "session", "") or "").strip().lower()) for b in allb}
        want = set(lbl.get(x) for x in bids if lbl.get(x) is not None)
        out = set(bids)
        for b in allb:
            if lbl.get(b.id) in want:
                out.add(b.id)
        return list(out)
    except Exception:
        return bids


def _bids_standalone(db, bids):
    """True if the selected batch is self-contained — it shows ONLY its own timetable/material/
    DPP/exam and NEVER inherits the shared global one. `standalone` column: True = own only,
    False = inherit global (legacy), NULL = auto (a 'Crash Course' is standalone by default; any
    other legacy batch inherits). An explicit True/False always wins over the name heuristic.
    Robust: the name heuristic works even if the standalone column hasn't been added yet on this
    DB (older deploy) — so a Crash Course is scoped correctly regardless of migration timing."""
    if not bids:
        return False
    from models import Batch
    explicit, names = {}, {}
    try:
        for _bid, _sval, _nm in db.query(Batch.id, Batch.standalone, Batch.name).filter(Batch.id.in_(bids)):
            explicit[_bid], names[_bid] = _sval, _nm or ""
    except Exception:
        # Legacy deployments without the standalone column can still use the name.
        try:
            names = dict(db.query(Batch.id, Batch.name).filter(Batch.id.in_(bids)).all())
        except Exception:
            pass
    for _bid in bids:
        _sv = explicit.get(_bid, None)
        if _sv is not None:
            if bool(_sv):
                return True
            continue   # explicit False -> this batch inherits global; skip the name heuristic
        if "crash" in (names.get(_bid, "") or "").lower():
            return True
    return False


def _bids_crash(db, bids):
    """True agar koi bhi selected batch ek CRASH COURSE hai (naam me 'crash').
    Crash course by-design SELF-CONTAINED hota hai — system isse hamesha standalone maanta hai
    (heal migration bhi crash courses ko jaan-boojh ke standalone chhodti hai). Agar kisi crash
    batch ka standalone flag galti se False (global-inherit) set ho gaya ho, to bhi uske TESTS
    sirf uske apne hone chahiye — doosre batch ya global test kabhi leak na ho. Isi liye exam
    scoping me ye flag se upar hai."""
    if not bids:
        return False
    from models import Batch
    try:
        for (_nm,) in db.query(Batch.name).filter(Batch.id.in_(bids)).all():
            if "crash" in (_nm or "").lower():
                return True
    except Exception:
        return False
    return False


def _has_own_exam(db, bids):
    """True agar in batch(es) ka apna koi test (Exam.batch_id in bids) hai. Aisa batch jise teacher
    ne EXPLICITLY tests assign kiye hain, uske students ko SIRF us batch ke apne tests dikhne chahiye
    (global/doosre batch ke nahi) — 'mein jo batch select karun, only uske tests' wala rule."""
    if not bids:
        return False
    from models import Exam
    try:
        return db.query(Exam.id).filter(Exam.batch_id.in_(bids)).first() is not None
    except Exception:
        return False


def _bids_inherit_global(db, bids):
    """True agar koi bhi selected batch EXPLICITLY global-inherit pe set hai (standalone=False).
    Aise legacy batches (Oct 2026 / April 2027) ko HAMESHA global (batch_id NULL) + apna content
    dono dikhna chahiye — chahe unka apna content ho ya na ho. Ye 'has_own' short-circuit ko
    bypass karta hai, taaki inka purana shared content kabhi gayab na ho."""
    if not bids:
        return False
    from models import Batch
    try:
        for (_sv,) in db.query(Batch.standalone).filter(Batch.id.in_(bids)).all():
            if _sv is False:
                return True
    except Exception:
        return False
    return False


def _archive_cond(Model, sp):
    """Batch Restart filter: default = sirf ACTIVE content (archive_gen_id IS NULL). Agar student ne
    ek visible 'Old' generation khola hai (sp._archive_gen set) to us generation ka content.
    hasattr guard: migration deploy na hua ho to no-op (safe)."""
    from sqlalchemy import true as _true
    if not hasattr(Model, "archive_gen_id"):
        return _true()
    g = getattr(sp, "_archive_gen", None)
    if g:
        return Model.archive_gen_id == g
    return Model.archive_gen_id.is_(None)


def _tt_batch_filter(db, sp, only_batch_id=None):
    from sqlalchemy import and_ as _and
    from models import TimetableEntry
    return _and(_tt_batch_filter_base(db, sp, only_batch_id), _archive_cond(TimetableEntry, sp))


def _exam_batch_filter(db, sp, only_batch_id=None):
    from sqlalchemy import and_ as _and
    from models import Exam
    return _and(_exam_batch_filter_base(db, sp, only_batch_id), _archive_cond(Exam, sp))


def _dpp_batch_filter(db, sp, only_batch_id=None):
    from sqlalchemy import and_ as _and
    from models import DppPack
    return _and(_dpp_batch_filter_base(db, sp, only_batch_id), _archive_cond(DppPack, sp))


def _mat_batch_filter(db, sp, only_batch_id=None):
    from sqlalchemy import and_ as _and
    from models import Material
    return _and(_mat_batch_filter_base(db, sp, only_batch_id), _archive_cond(Material, sp))


def _apply_archive_gen(db, sp, gen, batch=None):
    """Agar student ne ek VISIBLE 'Old' generation khola (gen param) -> sp._archive_gen set karo.
    Sirf tabhi jab wo archive is student ke batch ka ho AUR student_visible=True ho AUR restore na
    hua ho. Warna active (NULL) hi rahega. Isse 'Old' card ke peeche purana content dikhta hai."""
    sp._archive_gen = None
    try:
        g = int(gen or 0)
    except Exception:
        g = 0
    if not g:
        return
    try:
        from models import BatchArchive
        bids = set(_student_batch_ids(db, sp, batch) or [])
        a = db.query(BatchArchive).filter(BatchArchive.id == g).first()
        if a and a.student_visible and (a.batch_id in bids) and not a.restored_at:
            sp._archive_gen = g
    except Exception:
        sp._archive_gen = None


@router.get("/batch-archives")
def student_batch_archives(batch: int = 0, db: Session = Depends(get_db), current_user=Depends(get_student)):
    """Student ke selected batch ke VISIBLE 'Old' generations — Old/New card dikhane ke liye."""
    sp = get_student_profile(current_user, db)
    out = []
    try:
        from models import BatchArchive
        bids = _student_batch_ids(db, sp, batch or None) or []
        if bids:
            rows = (db.query(BatchArchive)
                    .filter(BatchArchive.batch_id.in_(bids),
                            BatchArchive.student_visible == True,
                            BatchArchive.restored_at.is_(None))
                    .order_by(BatchArchive.created_at.desc()).all())
            for a in rows:
                out.append({"id": a.id, "label": a.label or "Old session",
                            "tagged_old": bool(a.tagged_old),
                            "created_at": (a.created_at.strftime("%d %b %Y") if a.created_at else "")})
    except Exception:
        out = []
    return {"archives": out, "has_old": len(out) > 0}


def _tt_batch_filter_base(db, sp, only_batch_id=None):
    """A TimetableEntry filter scoped to the student's batch. If the batch has a subject mapping,
    show its batch-specific entries PLUS global entries of the subjects it offers (shared subjects).
    Otherwise: batch-specific if any exist, else legacy global. Backward compatible."""
    from models import TimetableEntry, BatchSubject
    from sqlalchemy import and_ as _and, or_ as _or
    bids = _student_batch_ids(db, sp, only_batch_id)
    if not bids:
        return TimetableEntry.batch_id.is_(None)
    # Standalone batch (naya/crash-course) -> SIRF apna timetable, global kabhi nahi (khaali to khaali).
    if _bids_standalone(db, bids):
        return TimetableEntry.batch_id.in_(bids)
    # Explicit inherit-global batch (Oct 2026 / April 2027) -> global + apna dono, hamesha.
    if _bids_inherit_global(db, bids):
        return _or(TimetableEntry.batch_id.is_(None), TimetableEntry.batch_id.in_(bids))
    # If the batch has ANY timetable of its own, show ONLY that batch's timetable — never pull
    # the global/legacy timetable of the subjects it merely offers. So a Crash Course that has
    # only a Physics timetable shows ONLY Physics, not the old global Biology/Chem/etc.
    has_specific = db.query(TimetableEntry.id).filter(TimetableEntry.batch_id.in_(bids)).first() is not None
    if has_specific:
        return TimetableEntry.batch_id.in_(bids)
    # Legacy batch with no timetable of its own -> fall back to the global entries of the
    # subjects it offers (Oct 2026 / April 2027 keep showing the shared global timetable).
    mapped = [r[0] for r in db.query(BatchSubject.subject)
              .filter(BatchSubject.batch_id.in_(bids)).distinct().all()]
    mapped = [m for m in mapped if m]
    if mapped:
        return _and(TimetableEntry.batch_id.is_(None), TimetableEntry.subject.in_(mapped))
    return TimetableEntry.batch_id.is_(None)


def _sel_batch_subjects(db, sp, batch=None):
    """The subjects to show for a student = the student's OWN enrolled subjects (sp.subjects).

    RULE (owner): "jo subjects student ke paas hain, bus wahi dikhein — na us se zyada, na kam."
    Pehle ye batch ki BatchSubject-map se INTERSECT karta tha, jisse agar batch-map me student ka
    koi subject listed nahi tha (e.g. Commerce batch-map me 'Mathematics' nahi, par student Maths
    padhta hai) to uska Maths DPP/material CHHUP jaata tha — yahi Garv wala bug tha. Ab seedha
    student ke apne subjects use hote hain (tests pehle se isi tarah chalte the).

    Batch-wise restriction (e.g. Physics-only Crash Course sirf Physics dikhaye) batch-SCOPING se
    automatically handle hota hai: us batch me sirf Physics ka content hota hai, aur baaki subjects
    ka content us batch me hota hi nahi — isliye student ko sirf Physics dikhta hai. Isliye subject
    ko student ke apne subjects tak rakhna safe + sahi hai."""
    return list(sp.subjects or [])


def _mine_batch_ids_expanded(db, sp, only_batch_id=None):
    """Student ke apne batch ids — duplicate batch records (same name+session) ke siblings sahit."""
    try:
        return list(_sibling_batch_ids(db, _student_batch_ids(db, sp, only_batch_id)) or [])
    except Exception:
        try:
            return list(_student_batch_ids(db, sp, only_batch_id) or [])
        except Exception:
            return []


def _dpp_visible_filter(db, sp, only_batch_id, subj_scope):
    """DPP visibility = batch-scope AND subject ∈ student ke APNE subjects.

    Rule: student ko sirf WAHI content dikhe jo (1) uske batch me hai (duplicate batch records ke
    siblings sahit) AUR (2) uske apne padhne wale subject ka hai — na us se zyada, na kam. Subject
    scope student ke apne subjects se aata hai (batch subject-map se NAHI), isliye Commerce batch ke
    map me 'Mathematics' na hone par bhi, agar student Maths padhta hai to uska batch-assigned Maths
    DPP dikhega; par jo subject student nahi padhta uska content us batch ko diya ho tab bhi NAHI
    dikhega."""
    from models import DppPack
    from sqlalchemy import and_ as _and
    return _and(_dpp_batch_filter(db, sp, only_batch_id),
                DppPack.subject.in_(list(subj_scope or [])))


def _exam_visible_filter(db, sp, only_batch_id=None):
    """Test visibility = batch-scope AND subject ∈ student ke APNE subjects (DPP wali hi logic)."""
    from models import Exam
    from sqlalchemy import and_ as _and
    return _and(_exam_batch_filter(db, sp, only_batch_id), _exam_subject_cond(db, sp))


def _exam_subject_cond(db, sp):
    """SUBJECT scope for TESTS = the student's OWN enrolled subjects (sp.subjects), name-variant
    tolerant. IMPORTANT: ye batch ki BatchSubject-mapping se INTERSECT nahi karta.
    Kyun: pehle `_sel_batch_subjects` batch-map se intersect karta tha, jिससे agar batch-map me
    student ka ek subject (e.g. Hindi) listed nahi tha to uska Hindi test CHHUP jaata tha — bug.
    Ab rule simple + bulletproof hai: 'student jo subject padhta hai, SIRF unhi ke test dikhein' —
    na us se zyada (jaise Maths/Home Science jo woh nahi padhta), na us se kam (Hindi jo padhta hai).
    Student ke paas koi subject hi na ho to over-restrict mat karo (true)."""
    from models import Exam
    from sqlalchemy import true as _true, or_ as _or
    own = list(getattr(sp, "subjects", None) or [])
    if not own:
        return _true()
    scope = list(_subj_scope_for(db, Exam, own))
    if not scope:
        return _true()
    # subject-less test (koi subject set hi nahi) ko block mat karo (legacy-safe).
    return _or(Exam.subject.in_(scope), Exam.subject.is_(None), Exam.subject == "")


def _exam_batch_filter_base(db, sp, only_batch_id=None):
    """Self-contained test scoping (mirrors _dpp_batch_filter) for the Exam model."""
    from models import Exam, TimetableEntry, Material, DppPack
    from sqlalchemy import or_ as _or, true as _true
    if not hasattr(Exam, "batch_id"):
        return _true()   # models.py without batch_id not deployed yet -> no scoping (safe)
    bids = _student_batch_ids(db, sp, only_batch_id)
    if not bids:
        return Exam.batch_id.is_(None)
    # membership duplicate batch records ko bhi cover kare (branch-faisle original bids pe hi)
    vids = _sibling_batch_ids(db, bids)
    # STRICT per-batch test isolation (user: "mein jo batch select karun, only uske tests dikhein").
    # (1) Crash Course -> hamesha strict (standalone flag galti se False ho tab bhi). (2) Jis batch
    # ko teacher ne apne tests assign kiye hain, wo bhi strict -> us batch ke students ko SIRF us
    # batch ke apne tests dikhein, GLOBAL/doosre batch ke NAHI. Ye inherit-global se UPAR hai taaki
    # ek crash/own-test batch me doosre batch ya global ke tests kabhi leak na ho. (Materials/DPP/
    # timetable apne alag filters se waise hi chalte hain — unpe koi asar nahi.)
    if _bids_crash(db, bids) or _has_own_exam(db, bids):
        return Exam.batch_id.in_(vids)
    if _bids_standalone(db, bids):
        return Exam.batch_id.in_(vids)
    if _bids_inherit_global(db, bids):
        return _or(Exam.batch_id.is_(None), Exam.batch_id.in_(vids))
    has_own = (db.query(TimetableEntry.id).filter(TimetableEntry.batch_id.in_(vids)).first() is not None
               or db.query(Material.id).filter(Material.batch_id.in_(vids)).first() is not None
               or db.query(DppPack.id).filter(DppPack.batch_id.in_(vids)).first() is not None
               or db.query(Exam.id).filter(Exam.batch_id.in_(vids)).first() is not None)
    if has_own:
        return Exam.batch_id.in_(vids)
    return _or(Exam.batch_id.is_(None), Exam.batch_id.in_(vids))


def _dpp_batch_filter_base(db, sp, only_batch_id=None):
    """Self-contained DPP scoping (mirrors _mat_batch_filter): a batch that has its OWN
    timetable/material/DPP shows ONLY its own DPP packs (a new Crash Course starts empty);
    a legacy batch (Oct 2026 / April 2027 / Stream 2) keeps showing the global DPP packs."""
    from models import DppPack, TimetableEntry, Material
    from sqlalchemy import or_ as _or, true as _true
    if not hasattr(DppPack, "batch_id"):
        return _true()
    bids = _student_batch_ids(db, sp, only_batch_id)
    if not bids:
        return DppPack.batch_id.is_(None)
    # membership duplicate batch records ko bhi cover kare (branch-faisle original bids pe hi)
    vids = _sibling_batch_ids(db, bids)
    if _bids_standalone(db, bids):
        return DppPack.batch_id.in_(vids)
    if _bids_inherit_global(db, bids):
        return _or(DppPack.batch_id.is_(None), DppPack.batch_id.in_(vids))
    has_own = (db.query(TimetableEntry.id).filter(TimetableEntry.batch_id.in_(vids)).first() is not None
               or db.query(Material.id).filter(Material.batch_id.in_(vids)).first() is not None
               or db.query(DppPack.id).filter(DppPack.batch_id.in_(vids)).first() is not None)
    if has_own:
        return DppPack.batch_id.in_(vids)
    return _or(DppPack.batch_id.is_(None), DppPack.batch_id.in_(vids))


def _mat_batch_filter_base(db, sp, only_batch_id=None):
    """Material filter scoped to the student's SELECTED batch.
    A 'self-contained' batch — one that has its OWN timetable or its OWN material — shows ONLY
    its own material (e.g. a new Crash Course starts empty, not the old global DPPs/notes).
    A legacy batch with neither (October 2026 / April 2027 / Stream 2, which use the shared
    global timetable) keeps showing the global/legacy material."""
    from models import Material, TimetableEntry
    from sqlalchemy import or_ as _or, true as _true
    if not hasattr(Material, "batch_id"):
        return _true()
    bids = _student_batch_ids(db, sp, only_batch_id)
    if not bids:
        return Material.batch_id.is_(None)
    if _bids_standalone(db, bids):
        return Material.batch_id.in_(bids)
    if _bids_inherit_global(db, bids):
        return _or(Material.batch_id.is_(None), Material.batch_id.in_(bids))
    has_own_tt = db.query(TimetableEntry.id).filter(TimetableEntry.batch_id.in_(bids)).first() is not None
    has_own_mat = db.query(Material.id).filter(Material.batch_id.in_(bids)).first() is not None
    if has_own_tt or has_own_mat:
        return Material.batch_id.in_(bids)
    return _or(Material.batch_id.is_(None), Material.batch_id.in_(bids))


@router.get("/batch-welcome")
def student_batch_welcome(batch: int = 0, db: Session = Depends(get_db), current_user=Depends(get_student)):
    """The welcome banner + message for the student's batch (for the first-time congrats popup).
    If a selected batch is passed, that batch's welcome is preferred."""
    sp = get_student_profile(current_user, db)
    from models import Batch
    # A switch persists in the background. Its explicit, validated batch must win
    # even if that POST has not completed, and an empty welcome stays empty.
    bid = _resolve_student_batch(db, sp, batch)
    if bid:
        b = db.query(Batch.name, Batch.session, Batch.banner_b64, Batch.welcome_message).filter(
            Batch.id == bid, Batch.active != False).first()
        if b and (b.banner_b64 or b.welcome_message):
            return {"batch": {"id": bid, "name": b.name, "session": b.session or "",
                              "banner": b.banner_b64 or "", "message": b.welcome_message or ""}}
    return {"batch": None}


@router.get("/my-batches")
def student_my_batches(db: Session = Depends(get_db), current_user=Depends(get_student), compact: bool = False):
    """The batches this student belongs to (for the student-side batch selector)."""
    sp = get_student_profile(current_user, db)
    from models import Batch, StudentBatch
    enr = db.query(StudentBatch.batch_id, StudentBatch.is_primary).filter(
        StudentBatch.student_id == sp.id).all()
    prim = {}
    for e in enr:
        prim[e.batch_id] = prim.get(e.batch_id, False) or bool(e.is_primary)
    if getattr(sp, "batch_id", None):
        prim[sp.batch_id] = True
    # Read memberships and courses once, reusing these rows for ranking.
    batch_query = db.query(Batch)
    if compact:
        batch_query = batch_query.options(defer(Batch.banner_b64))
    bmap = {b.id: b for b in batch_query.filter(
        Batch.id.in_(list(prim)), Batch.active != False).all()} if prim else {}
    bids = _enrolled_batches_ordered(db, sp, enrolled=enr, batch_map=bmap)
    _today = ist_today()
    out = []
    seen = set()                                          # collapse same-name course to the best (ranked) session card
    for bid in bids:
        if bid not in bmap:
            continue
        bb = bmap[bid]
        key = (bb.name or "").strip().lower()
        if key in seen:
            continue
        seen.add(key)
        _end = getattr(bb, "end_date", None)
        out.append({"id": bid, "name": bb.name, "is_primary": bool(prim.get(bid)),
                    "mode": getattr(bb, "mode", "live") or "live",
                    "is_new": bool(getattr(bb, "is_new", False)),
                    "session": getattr(bb, "session", "") or "",
                    "end_date": (_end.isoformat() if _end else ""),
                    "expired": bool(_end and _end < _today),
                    "banner": "" if compact else (getattr(bb, "banner_b64", "") or ""),
                    "message": getattr(bb, "welcome_message", "") or ""})
    # Default is deterministic. Only an explicit switch should persist it.
    active = _student_active_batch(db, sp, bids)
    if active and active not in {b["id"] for b in out} and active in bmap:
        # A hidden older session with the same course name has no selectable card.
        key = (bmap[active].name or "").strip().lower()
        active = next((b["id"] for b in out if (b["name"] or "").strip().lower() == key), active)
    return {"batches": out, "active_batch_id": active}


@router.post("/active-batch")
def student_set_active_batch(payload: dict = Body(...), db: Session = Depends(get_db), current_user=Depends(get_student)):
    """Student batch switch kare to SERVER pe persist -> har doosre device/session bhi wahi batch
    default le (same tests har jagah). Sirf valid enrolled batch accept hota hai."""
    sp = get_student_profile(current_user, db)
    try:
        eff = int(payload.get("batch_id") or 0)
    except (TypeError, ValueError):
        eff = 0
    if not eff or eff not in _enrolled_batches_ordered(db, sp):
        raise HTTPException(status_code=400, detail="Please select an enrolled batch.")
    if getattr(sp, "active_batch_id", None) != eff:
        sp.active_batch_id = eff
        db.commit()
        sp._active_batch_cached = eff
    return {"ok": True, "active_batch_id": eff}

def notify(db, user_id, title, message, notif_type, ref=None):
    # In-app deep-link: jab ref diya ho (doubt -> student id, DPP -> pack id), to ek
    # INTERNAL nav token "mvsnav:<ref>" link me store hota hai. Frontend isse pehchaan kar
    # notification click pe SEEDHA uss item (student ka doubt / woh DPP) par le jaata hai —
    # section pe atakta nahi. Ye token external URL nahi hai (video link se alag), isliye
    # frontend isko naye tab me kabhi nahi kholta.
    _link = None
    try:
        if ref is not None and str(ref).strip() != "":
            _link = "mvsnav:%s" % str(ref).strip()
    except Exception:
        _link = None
    n = Notification(user_id=user_id, title=title, message=message, notif_type=notif_type, link=_link)
    n._mvs_pushed = True   # neeche khud push kar rahe hain -> models auto-push listener skip kare
    db.add(n)
    try:
        import push_service, re as _re
        _t = _re.sub(r"^[\s\W_]*(?=[A-Za-z0-9ऀ-ॿ])", "", str(title or "")).strip() or "MVS Foundation"
        _pp = push_service.portal_for_user(db, user_id)   # recipient ka portal -> SAHI app khule
        # DEEP-LINK: tap karte hi SAHI section par (student root '/' par serve hoti hai -> helper sambhaalta hai).
        push_service.enqueue([user_id], _t, message, url=push_service.deeplink_url(_pp, notif_type, ref), portal=_pp)
    except Exception:
        pass

# ===== MVS brand logo (premium viewers ka header) — public branding, auth nahi =====
from fastapi import Request as _BrandRequest


@router.get("/logo")
def mvs_brand_logo(request: _BrandRequest):
    """Server pe rakhi logo.png/jpg ko serve karta hai (wahi file jo PDF header
    me bhi lagti hai). File na ho to 404 — frontend apna gold 'MVS' box dikhata hai."""
    import os
    from portal_assets import brand_response, web_logo
    try:
        import exam_pdf
        p = exam_pdf._logo_path()
    except Exception:
        p = None
    if not p or not os.path.exists(p):
        raise HTTPException(status_code=404, detail="No logo file on server")
    try:
        stat = os.stat(p)
        data, mime = web_logo(p, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size)
    except OSError:
        raise HTTPException(status_code=404, detail="No logo file on server")
    return brand_response(request, data, mime)

# ===== DASHBOARD =====
@router.get("/dashboard", response_model=StudentDashboard)
def student_dashboard(db: Session = Depends(get_db), current_user=Depends(get_student)):
    sp = get_student_profile(current_user, db)

    from models import Material
    dpps_total    = db.query(Material).options(defer(Material.content_b64)).filter(Material.subject.in_(sp.subjects or []), Material.material_type == "dpp").count()
    _answers = db.query(Material).options(defer(Material.content_b64)).filter(Material.student_id == sp.id, Material.material_type == "answer").all()
    _pids = [a.parent_id for a in _answers if a.parent_id]
    _pt = {}
    if _pids:
        for pm in db.query(Material).options(defer(Material.content_b64)).filter(Material.id.in_(_pids)).all():
            _pt[pm.id] = pm.material_type
    dpps_submitted = sum(1 for a in _answers if _pt.get(a.parent_id) == "dpp")
    tests_attempted = sum(1 for a in _answers if _pt.get(a.parent_id) == "test")
    tests_missed = 0
    doubts_asked    = db.query(Doubt).filter(Doubt.student_id == sp.id).count()
    doubts_resolved = db.query(Doubt).filter(Doubt.student_id == sp.id, Doubt.status == DoubtStatus.resolved).count()

    # Classes attended = test submissions + a rough count based on activity
    classes_attended = dpps_submitted  # proxy count

    return StudentDashboard(
        classes_attended=classes_attended,
        dpps_submitted=dpps_submitted,
        dpps_total=dpps_total,
        tests_attempted=tests_attempted,
        tests_missed=tests_missed,
        doubts_asked=doubts_asked,
        doubts_resolved=doubts_resolved
    )

# ===== ACADEMIC WORKSPACE (dashboard aggregation) =====
@router.get("/workspace")
def student_workspace(batch: int = 0, db: Session = Depends(get_db), current_user=Depends(get_student)):
    """Everything the redesigned dashboard needs, computed from real data:
    today's priority, pending work, per-subject material progress, study
    overview, upcoming deadlines, recent activity. No fabricated numbers."""
    from models import Material, MaterialView, TimetableEntry
    sp = get_student_profile(current_user, db)
    _ensure_batch_cols(db)
    batch = _resolve_student_batch(db, sp, batch)
    subs = _sel_batch_subjects(db, sp, batch)
    today = ist_today()

    # Metadata only. Resolve material scope once for all three sections.
    my_cls = _class_digits(sp.class_level) or _class_digits(sp.class_name)
    answers = db.query(Material.parent_id, Material.subject, Material.created_at).filter(
        Material.student_id == sp.id, Material.material_type == "answer").all()
    done_parents = {a.parent_id for a in answers if a.parent_id}
    scope = _subj_scope_for(db, Material, subs)
    materials = db.query(Material.id, Material.material_type, Material.subject, Material.class_name,
                         Material.chapter, Material.title).filter(
        Material.subject.in_(list(scope)), _mat_batch_filter(db, sp, batch),
        Material.material_type.in_(("notes", "dpp", "test"))).order_by(Material.id).all() if scope else []
    eligible = []
    if materials:
        from teacher_routes import _subj_class_digits
        catalog = _learning_subject_classes(db)
        official = {}
        for m in materials:
            if m.subject not in official:
                official[m.subject] = _subj_class_digits(db, m.subject, admin_classes=catalog)
            level = official[m.subject] or _class_digits(m.class_name)
            if not my_cls or not level or my_cls == level:
                eligible.append(m)
    notes = [m for m in eligible if m.material_type == "notes"]
    dpps = [m for m in eligible if m.material_type == "dpp"]
    tests = [m for m in eligible if m.material_type == "test"]
    pending_dpps = [m for m in dpps if m.id not in done_parents]
    pending_tests = [m for m in tests if m.id not in done_parents]

    # ---- online exams (ExamAttempt-based)
    pending_exams = []
    completed_online = 0
    # Use the very same per-class, per-copy-group selection as the Tests screen.
    exams, attempts = _student_exam_cards(db, sp, batch)
    now = ist_now()
    _board = _ep.board_ids(db, [e.id for e in exams])
    for ex in exams:
        attempt = attempts.get(ex.id)
        if attempt and attempt.status in ("pending", "grading", "marking", "graded"):
            completed_online += 1
            continue
        if ex.scheduled_at and (now < ex.scheduled_at or (ex.id not in _board and now >= _ep.due(ex))):
            continue
        pending_exams.append(ex)

    # A view outside this batch cannot inflate its progress above 100%.
    all_learn = notes + dpps + tests
    visible_ids = {m.id for m in all_learn}
    viewed_ids = set()
    if visible_ids:
        viewed_ids = visible_ids.intersection(v[0] for v in db.query(MaterialView.material_id).filter(
            MaterialView.student_id == sp.id).distinct())
    unread = [m for m in all_learn if m.id not in viewed_ids]

    # ---- per-subject material (chapter) progress
    prog = []
    progress_by_subject = {_subj_norm(sub): (set(), set()) for sub in subs}
    for m in all_learn:
        buckets = progress_by_subject.get(_subj_norm(m.subject))
        if buckets:
            key = m.chapter or m.title or ("m%d" % m.id)
            buckets[0].add(key)
            if m.id in viewed_ids or m.id in done_parents:
                buckets[1].add(key)
    for sub in subs:
        chaps, done = progress_by_subject[_subj_norm(sub)]
        total = len(chaps)
        prog.append({"subject": sub, "done": len(done), "total": total,
                     "pct": (round(len(done) * 100 / total) if total else 0)})

    # ---- upcoming deadlines from timetable entries flagged as test/exam/assignment
    deadlines = []
    try:
        _sc = _subj_scope_for(db, TimetableEntry, subs)
        from sqlalchemy import or_, func
        tt = db.query(TimetableEntry.subject, TimetableEntry.entry_type, TimetableEntry.entry_date,
                      TimetableEntry.chapter, TimetableEntry.part, TimetableEntry.class_name).filter(
            TimetableEntry.subject.in_(list(_sc)), _tt_batch_filter(db, sp, batch),
            TimetableEntry.entry_date >= today,
            func.lower(TimetableEntry.entry_type).in_(("test", "exam", "assignment", "dpp")),
            or_(TimetableEntry.status.is_(None), TimetableEntry.status != "pending")).all() if subs else []
        for e in tt:
            if my_cls and _class_digits(e.class_name) not in ("", my_cls):
                continue
            et = (getattr(e, "entry_type", "") or "").lower()
            if e.entry_date and e.entry_date >= today and et in ("test", "exam", "assignment", "dpp"):
                days = (e.entry_date - today).days
                deadlines.append({
                    "subject": _sc.get(e.subject, e.subject), "title": e.chapter or e.part or et.title(),
                    "type": et, "date": str(e.entry_date), "days_left": days,
                    "urgency": "high" if days <= 1 else ("med" if days <= 3 else "low")})
        deadlines.sort(key=lambda x: x["date"])
    except Exception:
        pass

    # ---- recent activity (my views/downloads/submissions)
    activity = []
    try:
        recent_views = db.query(MaterialView).filter(
            MaterialView.student_id == sp.id).order_by(MaterialView.created_at.desc()).limit(8).all()
        mids = [v.material_id for v in recent_views]
        mmap = {m.id: m for m in eligible if m.id in mids}
        for v in recent_views:
            m = mmap.get(v.material_id)
            if not m:
                continue
            verb = "Downloaded" if v.action == "download" else "Opened"
            activity.append({"text": "%s %s \u2014 %s" % (verb, (m.material_type or "material").title(),
                                                          m.title or m.subject or ""),
                             "subject": m.subject, "when": str(v.created_at)[:16]})
    except Exception:
        pass
    for a in sorted((a for a in answers if a.parent_id in visible_ids), key=lambda x: x.created_at or datetime.min, reverse=True)[:4]:
        activity.append({"text": "Submitted an answer sheet", "subject": a.subject,
                         "when": str(a.created_at)[:16]})
    activity = sorted(activity, key=lambda a: a["when"], reverse=True)[:8]

    # ---- today's priority: first pending high-value task
    priority = None
    if pending_exams:
        e = pending_exams[0]
        priority = {"kind": "test", "label": "Attempt %s Test" % (e.subject or ""),
                    "title": e.title, "action": "tests"}
    elif pending_tests:
        m = pending_tests[0]
        priority = {"kind": "test", "label": "Attempt %s Test" % (m.subject or ""),
                    "title": m.title, "action": "tests"}
    elif pending_dpps:
        m = pending_dpps[0]
        priority = {"kind": "dpp", "label": "Complete %s DPP" % (m.subject or ""),
                    "title": m.title, "action": "dpp"}
    elif unread:
        m = unread[0]
        priority = {"kind": "material", "label": "Read %s Material" % (m.subject or ""),
                    "title": m.title, "action": "materials"}
    else:
        priority = {"kind": "lecture", "label": "Watch today's lecture",
                    "title": "Open the Manish Verma Classes App", "action": "mvc"}

    # ---- today's tasks checklist
    tasks = [
        {"text": "Watch today's lecture", "done": False, "kind": "lecture"},
        {"text": "Complete a DPP", "done": len(pending_dpps) == 0 and len(dpps) > 0, "kind": "dpp"},
        {"text": "Attempt a Test", "done": (len(pending_tests) + len(pending_exams)) == 0 and bool(tests or completed_online), "kind": "test"},
        {"text": "Read study notes", "done": len(unread) == 0 and len(all_learn) > 0, "kind": "material"},
    ]

    return {
        "priority": priority,
        "tasks": tasks,
        "pending": {
            "dpps": len(pending_dpps), "tests": len(pending_tests) + len(pending_exams),
            "unread": len(unread), "deadlines_today": sum(1 for d in deadlines if d["days_left"] == 0),
        },
        "overview": {
            "materials_read": len(viewed_ids),
            "materials_total": len(all_learn),
            "dpp_pct": (round((len(dpps) - len(pending_dpps)) * 100 / len(dpps)) if dpps else 0),
            "test_pct": (round(100 * (len(tests) - len(pending_tests) + completed_online)
                               / (len(tests) + completed_online + len(pending_exams)))
                         if tests or completed_online or pending_exams else 0),
            "subjects": len(subs),
        },
        "material_progress": prog,
        "deadlines": deadlines[:6],
        "activity": activity,
    }


# ===== TIMETABLE (subject-filtered) =====
@router.get("/timetable")
def get_student_timetable(db: Session = Depends(get_db), current_user=Depends(get_student)):
    sp = get_student_profile(current_user, db)
    entries = db.query(Timetable).filter(
        Timetable.subject.in_(sp.subjects or []),
        Timetable.is_active == True
    ).order_by(Timetable.day_of_week, Timetable.start_time).all()
    return entries

# ===== TODAY'S CLASSES =====
@router.get("/classes/today")
def today_classes(db: Session = Depends(get_db), current_user=Depends(get_student)):
    sp = get_student_profile(current_user, db)
    classes = db.query(ClassEntry).filter(
        ClassEntry.subject.in_(sp.subjects or []),
        ClassEntry.scheduled_date == ist_today()
    ).order_by(ClassEntry.scheduled_time).all()
    result = []
    for c in classes:
        teacher_name = ""
        if c.teacher and c.teacher.user:
            teacher_name = c.teacher.user.name
        result.append({
            "id": c.id,
            "subject": c.subject,
            "class_name": c.class_name,
            "topic": c.topic,
            "scheduled_time": str(c.scheduled_time),
            "status": c.status,
            "drive_link": c.drive_link,
            "teacher_name": teacher_name
        })
    return result

# ===== MATERIALS (class notes + DPPs) =====
@router.get("/materials/notes")
def get_notes(db: Session = Depends(get_db), current_user=Depends(get_student)):
    """Get all uploaded class notes (PDFs) for student's subjects"""
    sp = get_student_profile(current_user, db)
    classes = db.query(ClassEntry).filter(
        ClassEntry.subject.in_(sp.subjects or []),
        ClassEntry.status == ClassStatus.done,
        ClassEntry.drive_link != None
    ).order_by(ClassEntry.scheduled_date.desc()).all()
    return [
        {
            "id": c.id,
            "subject": c.subject,
            "topic": c.topic,
            "date": str(c.scheduled_date),
            "drive_link": c.drive_link
        }
        for c in classes
    ]

@router.get("/materials/dpps")
def get_available_dpps(db: Session = Depends(get_db), current_user=Depends(get_student)):
    sp = get_student_profile(current_user, db)
    dpps = db.query(DPP).filter(
        DPP.subject.in_(sp.subjects or []),
        DPP.is_active == True
    ).all()
    # Mark which ones student has submitted
    submitted_ids = {s.dpp_id for s in db.query(DPPSubmission).filter(DPPSubmission.student_id == sp.id).all()}
    return [
        {
            "id": d.id,
            "subject": d.subject,
            "dpp_type": d.dpp_type,
            "reference": d.reference,
            "drive_link": d.drive_link,
            "submitted": d.id in submitted_ids
        }
        for d in dpps
    ]

# ===== DPP SUBMISSION =====
@router.post("/dpp/submit", response_model=DPPSubmissionOut)
def submit_dpp(req: DPPSubmissionCreate, db: Session = Depends(get_db), current_user=Depends(get_student)):
    sp = get_student_profile(current_user, db)

    # Check not already submitted
    existing = db.query(DPPSubmission).filter(
        DPPSubmission.dpp_id == req.dpp_id,
        DPPSubmission.student_id == sp.id
    ).first()
    if existing:
        raise HTTPException(status_code=400, detail="You have already submitted this DPP")

    sub = DPPSubmission(dpp_id=req.dpp_id, student_id=sp.id, drive_link=req.drive_link)
    db.add(sub)
    db.commit()
    db.refresh(sub)
    return sub

@router.get("/dpp/submissions")
def my_dpp_submissions(db: Session = Depends(get_db), current_user=Depends(get_student)):
    sp = get_student_profile(current_user, db)
    subs = db.query(DPPSubmission).filter(DPPSubmission.student_id == sp.id).all()
    return subs

# ===== TESTS =====
@router.get("/tests")
def get_student_tests(db: Session = Depends(get_db), current_user=Depends(get_student)):
    sp = get_student_profile(current_user, db)
    tests = db.query(Test).filter(
        Test.subject.in_(sp.subjects or []),
        Test.question_paper_link != None   # Only show if paper uploaded
    ).order_by(Test.test_date.desc()).all()

    submitted_test_ids = {s.test_id for s in db.query(TestSubmission).filter(TestSubmission.student_id == sp.id).all()}
    now = ist_now()
    result = []
    for t in tests:
        test_deadline = datetime.combine(t.test_date, t.test_time)
        submission_deadline = test_deadline + timedelta(hours=6)
        time_left_secs = max(0, int((test_deadline + timedelta(minutes=t.duration_mins) - now).total_seconds()))
        can_submit = now < submission_deadline
        result.append({
            "id": t.id,
            "subject": t.subject,
            "class_name": t.class_name,
            "test_date": str(t.test_date),
            "test_time": str(t.test_time),
            "duration_mins": t.duration_mins,
            "question_paper_link": t.question_paper_link,
            "status": t.status,
            "submitted": t.id in submitted_test_ids,
            "can_submit": can_submit,
            "time_left_secs": time_left_secs
        })
    return result

@router.post("/tests/submit", response_model=TestSubmissionOut)
def submit_test(req: TestSubmissionCreate, db: Session = Depends(get_db), current_user=Depends(get_student)):
    sp = get_student_profile(current_user, db)

    test = db.query(Test).filter(Test.id == req.test_id).first()
    if not test:
        raise HTTPException(status_code=404, detail="Test not found")

    now = ist_now()
    test_end = datetime.combine(test.test_date, test.test_time) + timedelta(minutes=test.duration_mins)
    submission_deadline = datetime.combine(test.test_date, test.test_time) + timedelta(hours=6)

    if now > submission_deadline:
        raise HTTPException(status_code=400, detail="The submission window has closed (6 hours after the test)")

    # Determine status
    if now <= test_end:
        sub_status = SubmissionStatus.submitted
    else:
        sub_status = SubmissionStatus.late_submitted

    existing = db.query(TestSubmission).filter(
        TestSubmission.test_id == req.test_id,
        TestSubmission.student_id == sp.id
    ).first()
    if existing:
        raise HTTPException(status_code=400, detail="This test is already submitted")

    sub = TestSubmission(test_id=req.test_id, student_id=sp.id, drive_link=req.drive_link, status=sub_status)
    db.add(sub)
    db.commit()
    db.refresh(sub)

    # Notify teacher
    if test.teacher and test.teacher.user:
        notify(db, test.teacher.user.id,
               f"Test Submitted — {current_user.name}",
               f"{current_user.name} submitted the {test.subject} test ({sub_status})",
               "test_submitted")
    db.commit()
    return sub

# ===== DOUBTS =====
def _norm_subj(s):
    return (s or "").strip().lower()


def _cls_digits(v):
    """Kisi bhi value se '10'/'12' nikaalo (jaise 'Class 12', '12A', 'UDAAN 10th')."""
    d = "".join(ch for ch in str(v or "") if ch.isdigit())
    for token in ("12", "10"):
        if token in d:
            return token
    return None

def _student_cls(sp):
    """Student ki class '10'/'12' — ek field khaali ho to doosre se (bulletproof):
    class_level -> batch_name -> class_name. Isse routing kabhi class ke bina na chale."""
    if sp is None:
        return None
    for v in (getattr(sp, "class_level", None), getattr(sp, "batch_name", None), getattr(sp, "class_name", None)):
        c = _cls_digits(v)
        if c:
            return c
    return None

def _tp_subject_match(tp, want, want_code_key):
    """Ek teacher ke against: (code_key_match, name_match, classes_set).
    code_key_match = teacher ka koi (subject,class) EXACT code-key (jaise c302) se match kare.
    classes_set = jin classes me teacher ye subject-naam padhata hai (ambiguity resolve ke liye)."""
    key_match = False
    name_match = False
    classes = set()
    # 1) subject_classes: [{subject, class}] — sacchai yahin hoti hai
    for scp in (tp.subject_classes or []):
        try:
            nm = (scp.get("subject") or "").strip()
            c = _cls_digits(scp.get("class") or scp.get("class_level") or "")
        except Exception:
            continue
        if not nm:
            continue
        if _norm_subj(_SR.raw_clean(nm) if _SR else nm) == want or _norm_subj(nm) == want:
            name_match = True
            if c:
                classes.add(c)
        if want_code_key and _SR is not None:
            try:
                if _SR.canon_key(nm, c) == want_code_key:
                    key_match = True
            except Exception:
                pass
    # 2) flat subjects (naam me code/class embedded ho sakta hai, jaise "English (302)")
    subs = tp.subjects or []
    if isinstance(subs, str):
        subs = [p for chunk in subs.split(",") for p in chunk.split("|")]
    for sname in subs:
        sname = (sname or "").strip()
        if not sname:
            continue
        if _norm_subj(_SR.raw_clean(sname) if _SR else sname) == want or _norm_subj(sname) == want:
            name_match = True
        if want_code_key and _SR is not None:
            try:
                if _SR.canon_key(sname, None) == want_code_key:   # naam me code ho to milega
                    key_match = True
            except Exception:
                pass
    return key_match, name_match, classes

def _teacher_for_subject(db, subject, cls=None, candidates=None):
    """Subject ka SAHI teacher — CLASS-AWARE & bulletproof.
    - English Class-12 (code 302) aur English Class-10 (code 202) ALAG teachers.
    - Priority: (1) class+code exact match -> wahi teacher (authoritative).
    - Agar subject sirf EK teacher padhata hai -> wahi (naam-only, safe).
    - Agar ek hi naam ko MULTIPLE teachers alag class me padhate hain (jaise English) to
      naam-only guess NAHI karte (warna Class-12 ka doubt Class-10 teacher ko chala jaata) —
      student ki class ka teacher hi, warna None (admin handle kare — galat class se behtar)."""
    want = _norm_subj(_SR.raw_clean(subject) if (_SR and subject) else subject)
    if not want:
        want = _norm_subj(subject)
    if not want:
        return None
    cls_d = _cls_digits(cls)
    # want_code_key sirf tab class-authoritative jab wo CODE-based ho (jaise 'c302')
    want_code_key = None
    if _SR is not None and cls_d:
        try:
            k = _SR.canon_key(subject, cls_d)
            if k and str(k).startswith("c"):
                want_code_key = k
        except Exception:
            want_code_key = None
    name_cands = []   # [(tp, classes_set)] jo is subject-naam ko padhate hain
    if candidates is None:
        candidates = db.query(TeacherProfile).options(defer(TeacherProfile.photo_b64)).all()
    for tp in candidates:
        km, nm_match, classes = _tp_subject_match(tp, want, want_code_key)
        if want_code_key and km:
            return tp                         # perfect class+code match — authoritative
        if nm_match:
            name_cands.append((tp, classes))
    if not name_cands:
        return None
    # distinct teachers
    uniq = []
    for tp, classes in name_cands:
        found = None
        for i, (t2, c2) in enumerate(uniq):
            if t2.id == tp.id:
                found = i
                break
        if found is None:
            uniq.append([tp, set(classes)])
        else:
            uniq[found][1] |= set(classes)
    if len(uniq) == 1:
        return uniq[0][0]                     # sirf ek teacher — safe (non-shared subject)
    # multiple teachers (class-shared subject jaise English): class match ZAROORI
    if cls_d:
        for tp, classes in uniq:
            if cls_d in classes:
                return tp
        # kisi ke subject_classes me class blank ho sakti hai -> agar sirf ek aisa teacher hai
        # jiski koi class hi set nahi, aur baaki sab doosri class ke hain, to use cls do
        no_class = [tp for tp, classes in uniq if not classes]
        if len(no_class) == 1:
            other_has_cls = any(classes and cls_d not in classes for tp, classes in uniq if tp.id != no_class[0].id)
            if other_has_cls:
                return no_class[0]
    # class nahi pata ya match nahi -> galat teacher se behtar unassigned (admin inbox)
    return None

@router.get("/teacher-for-subject")
def teacher_for_subject(subject: str, db: Session = Depends(get_db), current_user=Depends(get_student)):
    _sp = get_student_profile(current_user, db)
    tp = _teacher_for_subject(db, subject, _student_cls(_sp))
    if not tp or not tp.user:
        return {"found": False, "teacher_name": None, "teacher_id": None}
    return {"found": True, "teacher_name": tp.user.name, "teacher_user_id": tp.user.user_id, "teacher_id": tp.id, "has_photo": bool(tp.photo_b64)}

# ===== DOUBT RATE LIMIT (anti-spam) =====
# Kuch students ek saath bahut saare doubts bhej dete hain (chat spam). Uske liye
# 3-layer limit: (1) do consecutive doubts ke beech cooldown, (2) per-hour cap,
# (3) per-day cap. Admin config kar sakta hai (AppSetting 'doubt_rate_cfg').
import json as _json_rl

_DEFAULT_DOUBT_RATE = {"enabled": True, "cooldown_sec": 45, "per_hour": 8, "per_day": 25}

def _doubt_rate_cfg(db):
    from models import AppSetting
    cfg = dict(_DEFAULT_DOUBT_RATE)
    try:
        row = db.query(AppSetting).filter(AppSetting.key == "doubt_rate_cfg").first()
        if row and row.value:
            data = _json_rl.loads(row.value)
            if isinstance(data, dict):
                for k in list(cfg.keys()):
                    if k in data and data[k] is not None:
                        cfg[k] = data[k]
        cfg["enabled"] = bool(cfg["enabled"])
        cfg["cooldown_sec"] = max(0, int(cfg["cooldown_sec"] or 0))
        cfg["per_hour"] = max(0, int(cfg["per_hour"] or 0))
        cfg["per_day"] = max(0, int(cfg["per_day"] or 0))
    except Exception:
        cfg = dict(_DEFAULT_DOUBT_RATE)
    return cfg

def _doubt_rate_state(db, sp, cfg=None):
    """Current usage + blocked flag + next_allowed. created_at DB me UTC hai, isliye
    comparison utcnow se; display ke liye next_allowed ko IST ISO me convert karte hain."""
    from models import Doubt
    cfg = cfg or _doubt_rate_cfg(db)
    now = datetime.utcnow()
    hour_ago = now - timedelta(hours=1)
    day_ago = now - timedelta(days=1)
    recent = (db.query(Doubt.created_at)
              .filter(Doubt.student_id == sp.id, Doubt.created_at >= day_ago)
              .order_by(Doubt.created_at.desc()).all())
    times = [r[0] for r in recent if r[0]]
    used_day = len(times)
    used_hour = len([t for t in times if t >= hour_ago])
    last_at = times[0] if times else None
    next_allowed = now
    reason = None
    if cfg["enabled"]:
        if cfg["cooldown_sec"] and last_at is not None:
            cd_at = last_at + timedelta(seconds=cfg["cooldown_sec"])
            if cd_at > next_allowed:
                next_allowed, reason = cd_at, "cooldown"
        if cfg["per_hour"] and used_hour >= cfg["per_hour"]:
            hour_times = sorted([t for t in times if t >= hour_ago])
            idx = used_hour - cfg["per_hour"]
            base = hour_times[idx] if 0 <= idx < len(hour_times) else hour_times[0]
            h_at = base + timedelta(hours=1)
            if h_at > next_allowed:
                next_allowed, reason = h_at, "hour"
        if cfg["per_day"] and used_day >= cfg["per_day"]:
            day_times = sorted(times)
            idx = used_day - cfg["per_day"]
            base = day_times[idx] if 0 <= idx < len(day_times) else day_times[0]
            d_at = base + timedelta(days=1)
            if d_at > next_allowed:
                next_allowed, reason = d_at, "day"
    blocked = next_allowed > now
    retry = int((next_allowed - now).total_seconds()) if blocked else 0
    return {
        "enabled": cfg["enabled"], "blocked": blocked, "reason": reason,
        "retry_after_sec": max(0, retry),
        "next_allowed_iso": ist_iso(next_allowed) if blocked else None,
        "cooldown_sec": cfg["cooldown_sec"], "per_hour": cfg["per_hour"], "per_day": cfg["per_day"],
        "used_hour": used_hour, "used_day": used_day,
        "remaining_hour": (max(0, cfg["per_hour"] - used_hour) if cfg["per_hour"] else None),
        "remaining_day": (max(0, cfg["per_day"] - used_day) if cfg["per_day"] else None),
    }

def _fmt_wait(sec):
    sec = max(0, int(sec))
    if sec < 60:
        return "%d sec" % sec
    m, s = sec // 60, sec % 60
    if m < 60:
        return ("%d min %d sec" % (m, s)) if s else ("%d min" % m)
    h, m = m // 60, m % 60
    return ("%d hr %d min" % (h, m)) if m else ("%d hr" % h)

@router.get("/doubt-rate-status")
def student_doubt_rate_status(db: Session = Depends(get_db), current_user=Depends(get_student)):
    """Student ko batata hai ki abhi doubt bhej sakta hai ya nahi, aur agar nahi to
    kitni der baad (popup countdown ke liye). Portal ke Ask-a-Doubt section me use hota hai."""
    sp = get_student_profile(current_user, db)
    return _doubt_rate_state(db, sp)


@router.post("/doubts")
def ask_doubt(
    subject: str = Form(...),
    topic: str = Form(""),
    question: str = Form(...),
    teacher_id: int = Form(0),
    file: UploadFile = File(None),
    voice: UploadFile = File(None),
    db: Session = Depends(get_db),
    current_user=Depends(get_student)
):
    import base64
    if not (subject or "").strip():
        raise HTTPException(status_code=400, detail="Please select a subject first")
    sp = get_student_profile(current_user, db)
    # anti-spam: cooldown / hourly / daily limit
    _rl = _doubt_rate_state(db, sp)
    if _rl["blocked"]:
        wait = _fmt_wait(_rl["retry_after_sec"])
        if _rl["reason"] == "cooldown":
            msg = "Please wait %s before sending another doubt." % wait
        elif _rl["reason"] == "hour":
            msg = "You have reached the limit of %d doubts per hour. You can ask again in %s." % (_rl["per_hour"], wait)
        else:
            msg = "You have reached the daily limit of %d doubts. You can ask again in %s." % (_rl["per_day"], wait)
        raise HTTPException(status_code=429, detail=msg)
    # CLASS-AWARE authoritative routing: is subject+class ka teacher hamesha SAHI class ko jaaye.
    # Frontend galti se galat teacher_id bhej de (English 202 vs 302) to bhi class ka teacher
    # override karega. Class-teacher na mile (ambiguous) tabhi student ke chune teacher_id pe.
    tp = _teacher_for_subject(db, subject, _student_cls(sp))
    if tp is None and teacher_id:
        tp = db.query(TeacherProfile).filter(TeacherProfile.id == teacher_id).first()
    img_b64 = attach_mime = attach_name = None
    if file is not None:
        raw = file.file.read(20 * 1024 * 1024 + 1)
        if raw:
            if len(raw) > 20 * 1024 * 1024:
                raise HTTPException(status_code=400, detail="Attachment is larger than 20MB")
            img_b64 = __import__("r2_storage").store_file_value(__import__("r2_storage").new_key("doubt-img", file.filename or "img"), raw, file.content_type or "image/jpeg")
            attach_mime = file.content_type or "application/octet-stream"
            attach_name = (file.filename or "attachment")[:250]
    audio_b64 = None
    if voice is not None:
        vraw = voice.file.read(10 * 1024 * 1024 + 1)
        if vraw:
            if len(vraw) > 10 * 1024 * 1024:
                raise HTTPException(status_code=400, detail="Voice note is larger than 10MB")
            audio_b64 = __import__("r2_storage").store_file_value(__import__("r2_storage").new_key("doubt-audio", "voice.webm"), vraw, "audio/webm")
    doubt = Doubt(student_id=sp.id, teacher_id=(tp.id if tp else None),
                  subject=subject.strip(), topic=topic.strip(), question=question.strip(),
                  image_b64=img_b64, attach_mime=attach_mime, attach_name=attach_name,
                  audio_b64=audio_b64)
    db.add(doubt)
    db.flush()   # doubt.id abhi assign ho jaaye -> notification deep-link SEEDHA isi doubt card par le jaata hai
    if tp and tp.user:
        notify(db, tp.user_id, f"New Doubt — {current_user.name}",
               f"Subject: {subject} | Topic: {topic} | {question[:100]}", "new_doubt", ref=doubt.id)
    else:
        # Is subject ka koi teacher assign nahi — doubt kisi ke paas nahi jaayega.
        # Admin ko batao taaki Admin Inbox (Doubts page) se reply de sake.
        for au in db.query(User).filter(User.role == "admin", User.is_active == True).all():
            notify(db, au.id, "Unassigned Doubt — needs your reply",
                   f"{current_user.name} asked a {subject} doubt but no teacher is assigned for it. "
                   f"Open the Doubts page to reply.", "new_doubt")
    db.commit()
    db.refresh(doubt)
    return {"id": doubt.id, "message": "Doubt sent!" + (f" Teacher: {tp.user.name}" if tp and tp.user else "")}

def _doubt_media(b64, mime, name):
    return __import__("r2_storage").proxy_response(b64, mime or "application/octet-stream", (name or "file").replace(chr(34), ""), False, sniff=True)

def _own_doubt(did, db, current_user):
    sp = get_student_profile(current_user, db)
    d = db.query(Doubt).filter(Doubt.id == did, Doubt.student_id == sp.id).first()
    if not d:
        raise HTTPException(status_code=404, detail="Doubt not found")
    return d

@router.get("/doubt/{did}/image")
def student_doubt_image(did: int, db: Session = Depends(get_db), current_user=Depends(get_student)):
    d = _own_doubt(did, db, current_user)
    return _doubt_media(d.image_b64, d.attach_mime or "image/jpeg", d.attach_name)

@router.get("/doubt/{did}/voice")
def student_doubt_voice(did: int, db: Session = Depends(get_db), current_user=Depends(get_student)):
    d = _own_doubt(did, db, current_user)
    return _doubt_media(d.audio_b64, "audio/webm", "voice.webm")

@router.get("/doubt/{did}/answer-voice")
def student_doubt_answer_voice(did: int, db: Session = Depends(get_db), current_user=Depends(get_student)):
    d = _own_doubt(did, db, current_user)
    return _doubt_media(d.answer_audio_b64, "audio/webm", "answer.webm")

@router.get("/doubt/{did}/answer-file")
def student_doubt_answer_file(did: int, db: Session = Depends(get_db), current_user=Depends(get_student)):
    d = _own_doubt(did, db, current_user)
    return _doubt_media(d.answer_attach_b64, d.answer_attach_mime, d.answer_attach_name)

@router.get("/doubt-response/{rid}/attach")
def student_doubt_resp_attach(rid: int, db: Session = Depends(get_db), current_user=Depends(get_student)):
    from models import DoubtResponse, Doubt as _D
    sp = get_student_profile(current_user, db)
    r = db.query(DoubtResponse).get(rid)
    if not r or not getattr(r, "attach_key", None):
        raise HTTPException(status_code=404, detail="Not found")
    # sirf apne doubt ka attachment
    d = db.query(_D).filter(_D.id == r.doubt_id, _D.student_id == sp.id).first()
    if not d:
        raise HTTPException(status_code=404, detail="Not found")
    return _doubt_media(r.attach_key, r.attach_mime or "image/jpeg", r.attach_name or "attachment")

@router.get("/doubts")
def my_doubts(db: Session = Depends(get_db), current_user=Depends(get_student)):
    sp = get_student_profile(current_user, db)
    out = []
    # Project attachment presence in SQL. Do not transfer base64 files, voices
    # or teacher portraits to Python just to compute a boolean for a list card.
    from sqlalchemy import and_
    from models import DoubtResponse as DR

    def present(column, key):
        return and_(column.is_not(None), column != "").label(key)

    rows = (db.query(
        Doubt.id, Doubt.teacher_id, Doubt.subject, Doubt.topic, Doubt.question,
        Doubt.answer, Doubt.answer_image_link, Doubt.status, Doubt.created_at, Doubt.resolved_at,
        Doubt.assigned_to_admin, Doubt.attach_mime, Doubt.attach_name, Doubt.answer_attach_mime,
        present(Doubt.image_b64, "has_file"), present(Doubt.audio_b64, "has_voice"),
        present(Doubt.answer_audio_b64, "has_answer_voice"),
        present(Doubt.answer_attach_b64, "has_answer_file"),
        User.name.label("teacher_name"), present(TeacherProfile.photo_b64, "has_teacher_photo"))
        .select_from(Doubt)
        .outerjoin(TeacherProfile, TeacherProfile.id == Doubt.teacher_id)
        .outerjoin(User, User.id == TeacherProfile.user_id)
        .filter(Doubt.student_id == sp.id)
        .order_by(Doubt.created_at.desc(), Doubt.id.desc()).all())
    _rmap = {}
    if rows:
        replies = (db.query(DR.id, DR.doubt_id, DR.role, DR.author_name, DR.body,
                            DR.author_teacher_id, DR.created_at, DR.attach_mime,
                            present(DR.attach_key, "has_attach"))
                   .join(Doubt, DR.doubt_id == Doubt.id)
                   .filter(Doubt.student_id == sp.id)
                   .order_by(DR.doubt_id, DR.created_at, DR.id))
        for reply in replies:
            _rmap.setdefault(reply.doubt_id, []).append(reply)
    for d in rows:
        tname, tph = d.teacher_name or "", bool(d.has_teacher_photo)
        # v93: thread responses (student/teacher/admin sab ke replies) — ab prefetched map se
        resps = []
        try:
            for r in _rmap.get(d.id, []):
                resps.append({"id": r.id, "role": r.role, "author_name": r.author_name,
                              "body": r.body, "mine": (r.role == "student"),
                              "has_attach": bool(r.has_attach),
                              "attach_mime": getattr(r, "attach_mime", None),
                              "author_tid": (r.author_teacher_id if r.role == "teacher" else None),
                              "created_at": ist_iso(r.created_at)})
        except Exception:
            pass
        official = bool(getattr(d, "assigned_to_admin", False))
        # An admin resolving a doubt writes the same text and timestamp to
        # both tables. The thread holds the sender and any attached solution.
        # Keep both fields in the API for older clients and search.
        mirrored = (d.status == DoubtStatus.resolved and d.answer and d.resolved_at
                    and not (d.has_answer_voice or d.has_answer_file or d.answer_image_link)
                    and any(r.role == "admin" and r.created_at == d.resolved_at and r.body == d.answer
                            for r in _rmap.get(d.id, ())))
        out.append({"id": d.id, "subject": _subj_canon(d.subject), "topic": d.topic, "question": d.question,
                    **({"answer_in_thread": True} if mirrored else {}),
                    "answer": d.answer, "answer_image_link": d.answer_image_link,
                    "status": d.status.value if hasattr(d.status, "value") else d.status,
                    "created_at": ist_iso(d.created_at),
                    "teacher_id": d.teacher_id,
                    "teacher_name": ("MVS Foundation" if official else tname),
                    "has_teacher_photo": (False if official else tph),
                    "official": official, "responses": resps,
                    "has_file": bool(d.has_file), "attach_mime": d.attach_mime, "attach_name": d.attach_name,
                    "has_voice": bool(d.has_voice), "has_answer_voice": bool(d.has_answer_voice),
                    "has_answer_file": bool(d.has_answer_file), "answer_attach_mime": d.answer_attach_mime})
    return out

@router.post("/doubts/{doubt_id}/respond")
def student_doubt_respond(doubt_id: int, payload: dict, db: Session = Depends(get_db),
                          current_user=Depends(get_student)):
    """v93: student bhi apne doubt thread pe follow-up likh sakta hai."""
    from models import DoubtResponse
    sp = get_student_profile(current_user, db)
    d = db.query(Doubt).filter(Doubt.id == doubt_id, Doubt.student_id == sp.id).first()
    if not d:
        raise HTTPException(status_code=404, detail="Doubt not found")
    body = (payload.get("body") or "").strip()
    _ak = _am = _an = None
    if payload.get("attach_b64"):
        _am = payload.get("attach_mime") or "image/jpeg"
        try:
            _ak = __import__("r2_storage").normalize(payload["attach_b64"], "doubt-resp", _am)
            _an = (payload.get("attach_name") or "attachment")[:250]
        except Exception:
            _ak = _am = _an = None
    if not body and not _ak:
        raise HTTPException(status_code=400, detail="Response text is required")
    db.add(DoubtResponse(doubt_id=d.id, role="student", author_name=current_user.name, body=body,
                         attach_key=_ak, attach_mime=_am, attach_name=_an))
    # owner ko notify — admin ke paas ho to sabhi admins, warna current teacher
    if getattr(d, "assigned_to_admin", False):
        for au in db.query(User).filter(User.is_active == True, User.role == "admin").all():
            notify(db, au.id, "💬 Student Follow-up on Doubt",
                   f"{current_user.name} added a follow-up on their {d.subject or ''} doubt: {body[:120]}", "doubt")
    elif d.teacher_id:
        tp = db.query(TeacherProfile).filter(TeacherProfile.id == d.teacher_id).first()
        if tp and tp.user:
            notify(db, tp.user_id, "💬 Student Follow-up on Doubt",
                   f"{current_user.name} added a follow-up on their {d.subject or ''} doubt: {body[:120]}", "doubt")
    db.commit()
    return {"message": "Reply added"}

# ===== PROGRESS =====
@router.get("/progress")
def get_progress(
    period: str = "weekly",
    db: Session = Depends(get_db),
    current_user=Depends(get_student)
):
    sp = get_student_profile(current_user, db)
    now = ist_today()

    if period == "weekly":
        start = now - timedelta(days=now.weekday())
    elif period == "monthly":
        start = date(now.year, now.month, 1)
    else:  # quarterly
        quarter_month = ((now.month - 1) // 3) * 3 + 1
        start = date(now.year, quarter_month, 1)

    from models import Material
    _start_dt = datetime.combine(start, datetime.min.time())
    _answers = db.query(Material).options(defer(Material.content_b64)).filter(
        Material.student_id == sp.id, Material.material_type == "answer",
        Material.created_at >= _start_dt
    ).all()
    _pids = [a.parent_id for a in _answers if a.parent_id]
    _pt = {}
    if _pids:
        for pm in db.query(Material).options(defer(Material.content_b64)).filter(Material.id.in_(_pids)).all():
            _pt[pm.id] = pm.material_type
    dpps_submitted = sum(1 for a in _answers if _pt.get(a.parent_id) == "dpp")
    tests_attempted = sum(1 for a in _answers if _pt.get(a.parent_id) == "test")

    doubts_asked = db.query(Doubt).filter(
        Doubt.student_id == sp.id,
        Doubt.created_at >= datetime.combine(start, datetime.min.time())
    ).count()

    return {
        "period": period,
        "from": str(start),
        "to": str(now),
        "dpps_submitted": dpps_submitted,
        "tests_attempted": tests_attempted,
        "doubts_asked": doubts_asked
    }

# ===== NOTIFICATIONS =====
# Class-start (30-min "soon" + "LIVE") notifications. Source = TimetableEntry (wahi jisse student
# ki "Today's Classes" cards banti hain) -> notification EXACTLY un classes par aati hai jo student
# ko dikhti hain. Do jagah se fire hoti hai, dono SAME helper + SAME per-student dedup key use karti
# hain (kabhi double nahi):
#   1) Background scheduler (main.py _class_notif_loop) -> app BAND ho tab bhi push.
#   2) /notifications poll (request-triggered) -> app khula ho to bell turant fresh.

def _parse_tt_minutes(tstr):
    return clock_start(tstr)


def _student_window_classes(db, sp, now_min, today):
    """Is student ko AAJ jo classes dikhti hain (timetable-plan jaisa hi matching: subject-scope +
    batch + class-level + archive) unme se jo abhi SOON (0<delta<=30) ya LIVE (-15<=delta<=0) window
    me hain. Returns list of dicts: {id, subject, kind, mins, teacher_id, teacher_name, time}."""
    out = []
    try:
        from models import TimetableEntry, TeacherProfile, User as _User, Lecture
        from sqlalchemy import or_ as _or
        import re as _re
        subs = sp.subjects or []
        if not subs:
            return out
        _scope = _subj_scope_for(db, TimetableEntry, subs)
        if not _scope:
            return out
        es = db.query(TimetableEntry).filter(
            TimetableEntry.subject.in_(list(_scope.keys())),
            TimetableEntry.entry_date == today,
            _tt_batch_filter(db, sp, None),
            _or(TimetableEntry.status == None, TimetableEntry.status != 'pending')  # noqa: E711
        ).all()
        if not es:
            return out

        def _cls_norm(x):
            m = _re.search(r"\d+", str(x or ""))
            return m.group(0) if m else ""
        _my_cls = _cls_norm(sp.class_level) or _cls_norm(sp.class_name)
        if _my_cls:
            es = [e for e in es if (not _cls_norm(e.class_name)) or _cls_norm(e.class_name) == _my_cls]
        if not es:
            return out
        # DONE detection (card jaisa): completed flag YA linked active lecture (report/notes aa gaye).
        _ent_ids = [e.id for e in es]
        _done_ent = set()
        try:
            _done_ent.update(_student_lecture_links(db, es))
            for (eid,) in db.query(Lecture.timetable_entry_id).filter(
                    Lecture.is_active == True, _audience.unscoped(), Lecture.timetable_entry_id.in_(_ent_ids)):
                if eid:
                    _done_ent.add(eid)
        except Exception:
            pass
        _tmap = {}
        _tids = {e.teacher_id for e in es if e.teacher_id}
        if _tids:
            try:
                for _tid, _un in db.query(TeacherProfile.id, _User.name).join(
                        _User, TeacherProfile.user_id == _User.id).filter(
                        TeacherProfile.id.in_(_tids)):
                    _tmap[_tid] = _un or ""
            except Exception:
                pass

        seen = set()
        for e in es:
            if (getattr(e, "entry_type", "") or "chapter") != "chapter":
                continue
            if _audience.timetable_test_slot(e) or getattr(e, "linked_test_id", None):
                continue
            if e.completed or e.id in _done_ent:
                continue
            st_min = _parse_tt_minutes(getattr(e, "time_text", None))
            if st_min is None:
                continue
            delta = st_min - now_min
            if -15 <= delta <= 0:
                kind = "live"
            elif 0 < delta <= 30:
                kind = "soon"
            else:
                continue
            # mirror/duplicate (same subject+time, alag batch copy) -> ek hi notification
            _k = (_subj_norm(e.subject or ""), st_min, kind)
            if _k in seen:
                continue
            seen.add(_k)
            out.append({
                "id": e.id,
                "subject": _scope.get(e.subject, e.subject),
                "kind": kind,
                "mins": (max(1, delta) if kind == "soon" else 0),
                "teacher_id": e.teacher_id or 0,
                "teacher_name": _tmap.get(e.teacher_id, "") or "",
                "time": clock_display(getattr(e, "time_text", "")) or "",
            })
    except Exception:
        pass
    return out


def _emit_class_notif(db, user_id, info, today):
    """Ek class (info dict from _student_window_classes) ke liye student-wise notification banao —
    agar pehle se nahi bani. Dedup: Notification.batch_key = 'cls:<entry_id>:<kind>:<YYYY-MM-DD>'
    (ek class, ek kind, ek din me EK hi baar — scheduler + /notifications dono safe). Bell
    notification + push (push_service). image_url = teacher photo -> premium card me avatar.
    Returns True agar nayi notification bani (commit caller karega)."""
    try:
        kind = info.get("kind")
        eid = int(info.get("id") or 0)
        if not eid or kind not in ("soon", "live"):
            return False
        bkey = ("cls:%d:%s:%s" % (eid, kind, today.isoformat()))[:40]
        exists = db.query(Notification.id).filter(
            Notification.user_id == user_id,
            Notification.batch_key == bkey).first()
        if exists:
            return False
        subj = (info.get("subject") or "Class").strip()
        teacher_name = (info.get("teacher_name") or "").strip()
        tm = (info.get("time") or "").strip()
        tid = int(info.get("teacher_id") or 0)
        img = ("/api/student/teacher/%d/photo" % tid) if tid else None
        _with = (" with " + teacher_name) if teacher_name else ""
        _dash = (" - " + teacher_name) if teacher_name else ""
        if kind == "live":
            title = "LIVE now: %s" % subj
            message = "%s class is LIVE now%s. Join from Today's Classes." % (subj, _with)
            ntype = "class_live"
        else:
            _m = max(1, int(info.get("mins") or 1))
            title = "Starting soon: %s" % subj
            message = "%s class starts in %d min%s%s. Get ready!" % (
                subj, _m, _dash, ((" at " + tm) if tm else ""))
            ntype = "class_soon"
        # link None -> click par notifGo() type-map se Time Table / Today's Classes section par.
        _n = Notification(user_id=user_id, title=title, message=message,
                          notif_type=ntype, link=None, image_url=img, batch_key=bkey)
        _n._mvs_pushed = True   # neeche khud push -> models auto-push listener skip kare
        db.add(_n)
        # Push (app BAND ho to OS notification; khula ho to bell turant). notify() jaisa hi.
        try:
            import push_service
            _pp = push_service.portal_for_user(db, user_id)
            push_service.enqueue([user_id], title, message,
                                 url=push_service.deeplink_url(_pp, ntype, None), portal=_pp)
        except Exception:
            pass
        return True
    except Exception:
        return False


def _emit_window_notifs_for_sp(db, user_id, sp, now_min, today):
    """sp ke aaj ke SOON/LIVE classes nikaalo aur har ek ke liye notification emit karo.
    Returns kitni NAYI notifications bani. (commit caller karega.)"""
    made = 0
    try:
        for info in _student_window_classes(db, sp, now_min, today):
            if _emit_class_notif(db, user_id, info, today):
                made += 1
    except Exception:
        pass
    return made


def _check_class_start_notifs(db, current_user):
    """REQUEST-TRIGGERED path: student jab /notifications poll kare to uske aaj ke SOON/LIVE classes
    ke liye notification self-heal karo (app khula ho to bell turant fresh). Background scheduler
    (main.py) app band hone par push sambhaalta hai; dono same batch_key se dedup -> double nahi."""
    try:
        sp = get_student_profile(current_user, db)
        if not sp or not (sp.subjects or []):
            return
        now = ist_now()
        now_min = now.hour * 60 + now.minute
        if _emit_window_notifs_for_sp(db, current_user.id, sp, now_min, ist_today()):
            db.commit()
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass


@router.get("/notifications/head")
def notification_head(response: Response, db: Session = Depends(get_db), current_user=Depends(get_student)):
    """Small, indexed change check for an open student portal without device push."""
    response.headers["Cache-Control"] = "private, no-store"
    n = Notification
    newest = db.query(n.id).filter(n.user_id == current_user.id).order_by(n.id.desc()).limit(1).scalar()
    return {"latest": newest or 0}


@router.get("/notifications")
def get_notifications(db: Session = Depends(get_db), current_user=Depends(get_student)):
    # Best-effort: class-start (30-min + LIVE) notifications — request-triggered self-healing.
    try:
        _check_class_start_notifs(db, current_user)
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass
    # Best-effort: fire any due academic-calendar reminders (throttled + idempotent). This
    # is the most-hit student endpoint, so tentative-date reminders go out reliably even if
    # nobody opens the calendar page that day.
    try:
        import academic_calendar as _ac
        _ac.run_calendar_reminders(db)
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass
    rows = db.query(Notification).filter(
        Notification.user_id == current_user.id
    ).order_by(Notification.created_at.desc(), Notification.id.desc()).limit(50).all()
    # Purane notifications ka display bhi emoji-free karo (DB write kiye bina — detach).
    try:
        from models import _notif_clean
        for n in rows:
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
    return rows

def _community_mark_seen_from_notifs(db, user_id, post_ids):
    """Broadcast/popup bell notification padhte hi matching CommunityRead.seen_at set karo,
    taaki admin ka 'Seen' count sahi dikhe (pehle broadcast kabhi seen mark hi nahi hota tha
    kyunki broadcast bell me dikhta hai, kisi group me nahi -> Seen hamesha 0 rehta tha)."""
    if not post_ids:
        return
    try:
        from models import CommunityRead as _CR
        db.query(_CR).filter(_CR.user_id == user_id,
                             _CR.post_id.in_(list(post_ids)),
                             _CR.seen_at.is_(None)).update(
            {"seen_at": datetime.now()}, synchronize_session=False)
    except Exception:
        pass


def _pids_from_batch_keys(rows):
    pids = set()
    for (bk,) in rows:
        if bk and str(bk).startswith("cp_"):
            try:
                pids.add(int(str(bk)[3:]))
            except Exception:
                pass
    return pids


@router.patch("/notifications/read-all")
def mark_all_read(db: Session = Depends(get_db), current_user=Depends(get_student)):
    """Panel/bell view karte hi sab notifications ek saath read — badge/blink clear."""
    db.query(Notification).filter(Notification.user_id == current_user.id,
                                  Notification.is_read == False).update(
        {"is_read": True, "read_at": datetime.now()}, synchronize_session=False)
    # bell dekh li -> uske saare community broadcasts/popups ko bhi "seen" maano
    try:
        rows = db.query(Notification.batch_key).filter(
            Notification.user_id == current_user.id,
            Notification.batch_key.like("cp_%")).all()
        _community_mark_seen_from_notifs(db, current_user.id, _pids_from_batch_keys(rows))
    except Exception:
        pass
    db.commit()
    return {"ok": True}


@router.patch("/notifications/{notif_id}/read")
def mark_read(notif_id: int, db: Session = Depends(get_db), current_user=Depends(get_student)):
    n = db.query(Notification).filter(Notification.id == notif_id, Notification.user_id == current_user.id).first()
    if n:
        n.is_read = True
        if not n.read_at:
            n.read_at = datetime.now()
        # agar ye community broadcast/popup ka notification hai -> us post ko seen mark karo
        try:
            if n.batch_key and str(n.batch_key).startswith("cp_"):
                _community_mark_seen_from_notifs(db, current_user.id,
                                                 _pids_from_batch_keys([(n.batch_key,)]))
        except Exception:
            pass
        db.commit()
    return {"ok": True}


@router.patch("/notifications/{notif_id}/click")
def mark_notif_clicked(notif_id: int, db: Session = Depends(get_db), current_user=Depends(get_student)):
    """Student ne notification ke link pe click kiya — sender ke tracker ke liye record."""
    n = db.query(Notification).filter(Notification.id == notif_id, Notification.user_id == current_user.id).first()
    if n:
        if not n.clicked_at:
            n.clicked_at = datetime.now()
        # community broadcast/popup -> CommunityRead.clicked_at bhi set (clicked count ke liye)
        try:
            if n.batch_key and str(n.batch_key).startswith("cp_"):
                from models import CommunityRead as _CR
                pids = _pids_from_batch_keys([(n.batch_key,)])
                if pids:
                    _now = datetime.now()
                    db.query(_CR).filter(_CR.user_id == current_user.id,
                                         _CR.post_id.in_(list(pids)),
                                         _CR.seen_at.is_(None)).update(
                        {"seen_at": _now}, synchronize_session=False)
                    db.query(_CR).filter(_CR.user_id == current_user.id,
                                         _CR.post_id.in_(list(pids))).update(
                        {"clicked_at": _now}, synchronize_session=False)
        except Exception:
            pass
        n.is_read = True
        if not n.read_at:
            n.read_at = datetime.now()
        db.commit()
    return {"ok": True}

# ===== PROFILE & SUBJECT SELECTION =====
def _session_label(db, sid):
    # oct2026 -> 'October 2026', stream2 -> 'Stream 2'
    if not sid:
        return ''
    try:
        from syllabus_routes import _sessions
        for x in _sessions(db):
            if (x.get('id') or '') == sid:
                lbl = x.get('label') or ''
                return lbl.replace(' Public Examination', '').replace(' Examination', '') or sid
    except Exception:
        pass
    return sid


@router.get("/profile")
def get_profile(db: Session = Depends(get_db), current_user=Depends(get_student)):
    sp = get_student_profile(current_user, db)
    # batch ka session — hamesha batch name ke saath dikhana hai
    _bses = ""
    try:
        from models import Batch as _B
        if sp.batch_id:
            _bb = db.query(_B.session).filter(_B.id == sp.batch_id).first()
            if _bb and (_bb.session or "").strip():
                _bses = _bb.session.strip()
    except Exception:
        _bses = ""
    exam_label = _session_label(db, sp.exam_session)
    if not _bses:
        _bses = exam_label or ""
    _bnm = (sp.batch_name or "").strip()
    _blabel = (_bnm + (" — " + _bses if _bses else "")) if _bnm else ""
    return {
        "name": current_user.name,
        "user_id": current_user.user_id,
        "phone": sp.phone,
        "email": sp.email,
        "class_level": sp.class_level,
        "medium": sp.medium,
        "subjects": _catalog28(db).labels(sp.subjects,sp.class_level,sp.class_name),
        "batch": sp.batch,
        "batch_name": sp.batch_name,
        "batch_session": _bses,
        "batch_label": _blabel,
        "class_name": sp.class_name,
        "exam_session": sp.exam_session,
        "exam_session_label": exam_label,
        "exam_stream": sp.exam_stream,
        "nios_ref": sp.nios_ref,
        "has_photo": _has_student_photo(db, sp.id),
        "source": (getattr(sp, "source", None) or "mvs_app"),
        "setup_done": _sf_setup_done(db, sp.id)
    }

@router.post("/update-profile")
def student_update_profile(payload: dict = Body(...), db: Session = Depends(get_db), current_user=Depends(get_student)):
    """Student self-service: update ONLY medium, exam_session and nios_ref.
    Name / phone / email / batch / subjects are NOT student-editable. Writes straight to
    the profile so the admin panel reflects the change live (no separate sync needed)."""
    sp = get_student_profile(current_user, db)
    changed = []
    if "medium" in payload:
        m = (payload.get("medium") or "").strip()
        if m in ("Hindi", "English", "Both"):
            sp.medium = m
            changed.append("medium")
    if "exam_session" in payload:
        raw = (payload.get("exam_session") or "").strip()
        if raw:
            sid = ""
            try:
                from admin_routes import _map_session_text, _stream_for_session
                sid = _map_session_text(db, raw) or (raw if re.fullmatch(r"[a-z0-9_]+", raw or "", re.I) else "")
            except Exception:
                sid = raw if re.fullmatch(r"[a-z0-9_]+", raw or "", re.I) else ""
            if sid:
                sp.exam_session = sid
                try:
                    from admin_routes import _stream_for_session
                    stv = _stream_for_session(db, sid)
                    if stv:
                        sp.exam_stream = stv
                except Exception:
                    pass
                changed.append("exam_session")
    if "nios_ref" in payload:
        ref = (payload.get("nios_ref") or "").strip().upper()[:40]
        sp.nios_ref = ref or None
        changed.append("nios_ref")
    db.commit()
    return {"ok": True, "changed": changed, "medium": sp.medium,
            "exam_session": sp.exam_session, "exam_session_label": _session_label(db, sp.exam_session),
            "exam_stream": sp.exam_stream, "nios_ref": sp.nios_ref}


@router.post("/request-subject-change")
def student_request_subject_change(payload: dict = Body(...), db: Session = Depends(get_db), current_user=Depends(get_student)):
    """Students can't change subjects themselves — they send a request to the admin.
    Creates a notification for every admin with the student's details + requested subjects.
    Admin then applies it from the student's Edit screen (auto-syncs everywhere)."""
    from models import Notification, User, UserRole
    sp = get_student_profile(current_user, db)
    want = payload.get("subjects") or []
    want = [str(s).strip() for s in want if str(s).strip()][:20]
    note = (payload.get("note") or "").strip()[:300]
    if not want and not note:
        raise HTTPException(status_code=400, detail="Please pick the subjects you want or add a note.")
    # DUPLICATE GUARD: pehle se koi subject request pending ho to dusra mat banne do
    try:
        from admin_routes import _has_pending_request as _hpr
        if _hpr(db, sp.id, "subject"):
            return {"ok": False, "pending": True,
                    "message": "You already have a subject-change request pending. You can't send a new one until the admin approves or rejects it."}
    except Exception:
        pass
    cur = ", ".join(sp.subjects or []) or "—"
    req = ", ".join(want) or "—"
    title = "Subject change request"
    msg = ("%s (%s%s) wants a subject change.\nCurrent: %s\nRequested: %s%s"
           % (current_user.name or "A student", (sp.phone or "no phone"),
              (" · Class " + sp.class_level) if sp.class_level else "",
              cur, req, ("\nNote: " + note) if note else ""))
    try:
        from admin_routes import admins_for_section as _afs
        _adm = _afs(db, "requests")
    except Exception:
        from models import User, UserRole
        _adm = db.query(User).filter(User.role == UserRole.admin, User.is_active == True).all()
    for a in _adm:
        db.add(Notification(user_id=a.id, title="\U0001f4da " + title, message=msg,
                            notif_type="subject_request"))
    db.commit()
    try:
        from admin_routes import add_student_request
        from datetime import datetime as _dt
        add_student_request(db, {"type": "subject", "student_id": sp.id,
                                 "name": current_user.name or "", "phone": sp.phone or "",
                                 "class_level": sp.class_level or "", "requested": want,
                                 "note": note, "at": _dt.utcnow().isoformat()})
    except Exception:
        pass
    return {"ok": True, "message": "Your request has been sent to the admin. They'll update your subjects soon."}


@router.post("/request-batch-change")
def student_request_batch_change(payload: dict = Body(...), db: Session = Depends(get_db), current_user=Depends(get_student)):
    """Batch shown is wrong / student wants a different batch -> send a request to the admin
    (batch is not student-editable). Admin approves it from the Student Requests section."""
    from models import Notification, User, UserRole
    sp = get_student_profile(current_user, db)
    bn = (payload.get("batch_name") or "").strip()[:80]
    note = (payload.get("note") or "").strip()[:300]
    if not bn and not note:
        raise HTTPException(status_code=400, detail="Please choose the batch you want or add a note.")
    # DUPLICATE GUARD: pehle se koi batch request pending ho to dusra mat banne do
    try:
        from admin_routes import _has_pending_request as _hpr
        if _hpr(db, sp.id, "batch"):
            return {"ok": False, "pending": True,
                    "message": "You already have a batch-change request pending. You can't send a new one until the admin approves or rejects it."}
    except Exception:
        pass
    # session label (batch ke aage dikhane ke liye)
    _ses_label = ""
    try:
        from admin_routes import _norm_session_label as _nsl
        _ses_label = _nsl(db, sp.exam_session or "") or ""
    except Exception:
        _ses_label = ""
    cur = sp.batch_name or "\u2014"
    msg = ("%s (%s%s) says their batch is wrong / wants a change.\nCurrent: %s\nRequested: %s%s"
           % (current_user.name or "A student", (sp.phone or "no phone"),
              (" \u00b7 Class " + sp.class_level) if sp.class_level else "",
              cur, (bn or "\u2014"), ("\nNote: " + note) if note else ""))
    try:
        from admin_routes import admins_for_section as _afs
        _adm = _afs(db, "requests")
    except Exception:
        _adm = db.query(User).filter(User.role == UserRole.admin, User.is_active == True).all()
    for a in _adm:
        db.add(Notification(user_id=a.id, title="\U0001f501 Batch change request", message=msg,
                            notif_type="batch_request"))
    db.commit()
    try:
        from admin_routes import add_student_request
        from datetime import datetime as _dt
        add_student_request(db, {"type": "batch", "student_id": sp.id,
                                 "name": current_user.name or "", "phone": sp.phone or "",
                                 "class_level": sp.class_level or "", "requested": bn,
                                 "exam_session": sp.exam_session or "", "session_label": _ses_label,
                                 "note": note, "at": _dt.utcnow().isoformat()})
    except Exception:
        pass
    return {"ok": True, "message": "Your batch change request has been sent to the admin."}


@router.get("/my-requests")
def student_my_requests(db: Session = Depends(get_db), current_user=Depends(get_student)):
    """Student ke apne PENDING change-requests (batch/subject). Frontend isse modal khulne par
    check karta hai: agar pehle se pending hai to dobara form nahi, 'already pending' dikhata hai.
    Returns {'pending': {'batch': {...}, 'subject': {...}}} — jo type pending nahi, wo absent."""
    sp = get_student_profile(current_user, db)
    try:
        from admin_routes import _student_requests_list
        lst = _student_requests_list(db)
    except Exception:
        lst = []
    pend = {}
    for r in lst:
        if (r.get("status") or "pending") == "pending" and int(r.get("student_id", 0) or 0) == sp.id:
            t = r.get("type") or ""
            if t and t not in pend:
                pend[t] = {"id": r.get("id"), "at": r.get("at", ""),
                           "requested": r.get("requested"), "note": r.get("note", ""),
                           "session_label": r.get("session_label", "")}
    return {"pending": pend}


from subject_identity import (active_options as _options28, validated_labels as _validate28,
                              catalog as _catalog28, normalize_class as _level28)

@router.get("/available-subjects")
def available_subjects(class_level: str, db: Session = Depends(get_db), current_user=Depends(get_student)):
    return [{"name":s["name"],"code":s["code"]} for s in _options28(db,class_level)]

# Batch master list: name -> (class_level, session_bucket)
STUDENT_BATCHES = {
    "Lakshya Science":  ("12", "stream2"),
    "Lakshya Commerce": ("12", "stream2"),
    "Lakshya Arts":     ("12", "stream2"),
    "Manzil Batch":     ("12", "stream2"),
    "Udaan Class 10":   ("10", "stream2"),
    "Aarambh Batch":    ("10", "stream2"),
    "Safalta Batch":    ("12", "syc"),
    "Jeet Batch":       ("10", "syc"),
}

@router.get("/batches")
def student_batches(db: Session = Depends(get_db), current_user=Depends(get_student)):
    """Batch list for the onboarding screen — restricted to the student's admission class when known.
    Includes the hardcoded batches PLUS any active Batch entities (crash courses etc.)."""
    items = [{"name": n, "class_level": c[0]} for n, c in STUDENT_BATCHES.items()]
    seen = {b["name"] for b in items}
    # active Batch entities (crash courses, new batches) — class from name heuristic
    try:
        from models import Batch
        for b in db.query(Batch.name, Batch.class_level, Batch.active):
            nm = (b.name or "").strip()
            if not nm or nm in seen:
                continue
            if getattr(b, "active", True) is False:
                continue
            # Admin ne batch pe explicit class set ki ho to WAHI use karo (naam se guess nahi).
            cl = (getattr(b, "class_level", None) or "").strip()
            if cl not in ("10", "12"):
                low = nm.lower()
                cl = "10" if ("10" in low or "udaan" in low or "aarambh" in low or "jeet" in low) else "12"
            items.append({"name": nm, "class_level": cl})
            seen.add(nm)
    except Exception:
        pass
    try:
        sp = get_student_profile(current_user, db)
        cls = (sp.class_level or "").strip()
        if cls in ("10", "12"):
            items = [b for b in items if b["class_level"] == cls]
    except Exception:
        pass
    return items

@router.post("/set-subjects")
def set_subjects(payload: dict, db: Session = Depends(get_db), current_user=Depends(get_student)):
    sp = get_student_profile(current_user, db)
    class_level = payload.get("class_level")
    subjects = payload.get("subjects", [])
    medium = (payload.get("medium") or "").strip()
    batch_name = (payload.get("batch_name") or "").strip()
    if batch_name:
        if batch_name not in STUDENT_BATCHES:
            raise HTTPException(status_code=400, detail="Please select a valid batch")
        batch_class = STUDENT_BATCHES[batch_name][0]  # ("10" / "12", stream)
        # BULLETPROOF: if the student's class is already known from their admission (MVS Portal),
        # the batch MUST match it — a Class 12 student can't be flipped to a Class 10 batch by
        # picking the wrong one. (Admin can still change the class from the Edit screen.)
        admission_class = (sp.class_level or "").strip()
        if admission_class in ("10", "12") and batch_class != admission_class:
            raise HTTPException(status_code=400,
                detail=f"Your admission is for Class {admission_class}. Please choose a Class {admission_class} batch.")
        class_level = batch_class  # batch decides the class
    if class_level not in ("10", "12"):
        raise HTTPException(status_code=400, detail="Please select Class 10 or 12")
    if medium and medium not in ("Hindi", "English"):
        raise HTTPException(status_code=400, detail="Please select Hindi or English medium")
    if not subjects:
        raise HTTPException(status_code=400, detail="Please select at least one subject")
    if _level28(sp.class_level) and _level28(sp.class_level) != class_level:
        raise HTTPException(400,"Choose subjects for your registered class.")
    subjects = _validate28(db,class_level,subjects,active_only=True)
    if len(subjects) > 7:
        raise HTTPException(status_code=400, detail="Maximum 7 subjects are allowed")
    sp.class_level = class_level
    sp.subjects = subjects
    if medium:
        sp.medium = medium
    if batch_name:
        sp.batch_name = batch_name
    db.commit()
    return {"message": "Profile saved successfully!", "subjects": subjects,
            "class_level": class_level, "medium": sp.medium, "batch_name": sp.batch_name}


def _valid_setup_batch(db, batch_name):
    """batch_name valid hai? (hardcoded list ya active Batch entity) -> (ok, class_level)."""
    if batch_name in STUDENT_BATCHES:
        return True, STUDENT_BATCHES[batch_name][0]
    try:
        from models import Batch
        b = db.query(Batch.class_level, Batch.active).filter(
            Batch.name == batch_name, Batch.active.isnot(False)).first()
        if b and getattr(b, "active", True) is not False:
            cl = (getattr(b, "class_level", None) or "").strip()
            if cl not in ("10", "12"):
                low = (batch_name or "").lower()
                cl = "10" if ("10" in low or "udaan" in low or "aarambh" in low or "jeet" in low) else "12"
            return True, cl
    except Exception:
        pass
    return False, ""


@router.post("/setup-profile")
def setup_profile(payload: dict = Body(...), db: Session = Depends(get_db), current_user=Depends(get_student)):
    """Naya premium profile setup (ek page): name, class, exam session, batch, medium, subjects,
    NIOS ref aur PASSWORD. Password set hone par login (hashed) + admin-copy (plain) dono store.
    setup_done=True -> forced re-onboarding rukta hai. Login flow ko haath nahi lagata."""
    from security import hash_password
    sp = get_student_profile(current_user, db)
    name = (payload.get("name") or "").strip()
    exam_session = (payload.get("exam_session") or "").strip()
    batch_name = (payload.get("batch_name") or "").strip()
    medium = (payload.get("medium") or "").strip()
    subjects = payload.get("subjects") or []
    nios_ref = (payload.get("nios_ref") or "").strip()
    password = (payload.get("password") or "").strip()
    photo_b64 = payload.get("photo_b64")
    ok_batch, batch_class = _valid_setup_batch(db, batch_name)
    # ---- validation: sab mandatory, jo blank ho wo detail me batao
    missing = []
    if not name:
        missing.append("Name")
    if not ok_batch:
        missing.append("Batch")
    if medium not in ("Hindi", "English"):
        missing.append("Medium")
    if not subjects:
        missing.append("Subjects")
    if not exam_session:
        missing.append("Exam Session")
    if not nios_ref:
        missing.append("NIOS Reference Number")
    if len(password) < 4:
        missing.append("Password (min 4 chars)")
    # Photo ab OPTIONAL hai (frontend ke saath consistent) — iske bina bhi setup complete hoga.
    if missing:
        raise HTTPException(status_code=400, detail="Please fill: " + ", ".join(missing))
    # bulletproof class match (jaise set-subjects)
    admission_class = (sp.class_level or "").strip()
    if admission_class in ("10", "12") and batch_class in ("10", "12") and batch_class != admission_class:
        raise HTTPException(status_code=400,
            detail=f"Your admission is for Class {admission_class}. Please choose a Class {admission_class} batch.")
    class_level = batch_class if batch_class in ("10", "12") else (admission_class or "12")
    subjects = _validate28(db,class_level,subjects,active_only=True)
    if len(subjects) > 7:
        raise HTTPException(status_code=400, detail="Maximum 7 subjects are allowed.")
    # ---- save
    if name and sp.user:
        sp.user.name = name
    sp.class_level = class_level
    sp.subjects = subjects
    sp.medium = medium
    sp.batch_name = batch_name
    sp.exam_session = exam_session
    sp.nios_ref = nios_ref
    if photo_b64:
        sp.photo_b64 = photo_b64
    if sp.user:
        sp.user.password = hash_password(password)   # login (secure)
    sp.plain_password = password                     # admin copy (send if forgotten)
    _sf_set(db, sp.id, setup_done=True, forgot_pw=False)
    # Batch ko SESSION ke hisaab se resolve karo (name-only .first() galat session pakad leta tha).
    try:
        from admin_routes import _map_session_text, _realign_one
        # exam_session ko canonical id me badlo taaki _realign_one sahi session-label nikaale
        try:
            _mapped = _map_session_text(db, exam_session)
            if _mapped:
                sp.exam_session = _mapped
        except Exception:
            pass
        _realign_one(db, sp)
    except Exception:
        try:
            from models import Batch
            b = db.query(Batch).filter(Batch.name == batch_name).first()
            if b:
                sp.batch_id = b.id
        except Exception:
            pass
    db.commit()
    return {"ok": True, "message": "Profile setup complete."}


@router.get("/setup-status")
def setup_status(db: Session = Depends(get_db), current_user=Depends(get_student)):
    """Frontend ko batata hai profile setup (password ke saath) ho chuka hai ya nahi + prefill data."""
    sp = get_student_profile(current_user, db)
    return {
        "setup_done": _sf_setup_done(db, sp.id),
        "name": (sp.user.name if sp.user else "") or "",
        "phone": sp.phone or "",
        "class_level": sp.class_level or "",
        "batch_name": sp.batch_name or "",
        "medium": sp.medium or "",
        "subjects": _catalog28(db).labels(sp.subjects,sp.class_level,sp.class_name),
        "exam_session": sp.exam_session or "",
        "nios_ref": sp.nios_ref or "",
        "has_photo": bool(getattr(sp, "photo_b64", None)),
    }


@router.post("/forgot-password")
def student_forgot_password(db: Session = Depends(get_db), current_user=Depends(get_student)):
    """Student forgot-password request — admin ke request list me aa jaata hai (name + phone +
    password copy karke WhatsApp pe bhej dega)."""
    sp = get_student_profile(current_user, db)
    _sf_set(db, sp.id, forgot_pw=True)
    return {"ok": True, "message": "Request sent. Admin will share your password shortly."}


# ===== TIMETABLE PLAN (chapter-wise, subject filtered) =====
@router.get("/my-subjects-mode")
def student_subject_modes(db: Session = Depends(get_db), current_user=Depends(get_student)):
    """Which of the student's subjects are LIVE (have a timetable) and which are
    RECORDED (watched in the Manish Verma Classes App). Recorded subjects have no
    timetable, so the portal shows a 'watch in the app' card instead of nothing."""
    from models import AvailableSubject
    sp = get_student_profile(current_user, db)
    subs = sp.subjects or []
    if not subs:
        return {"live": [], "recorded": []}
    cat = _catalog28(db)
    level, courses, _issues = cat.enrolled(subs,sp.class_level,sp.class_name)
    modes = {s["code"]:s["mode"] for s in _options28(db,level)}
    live, rec = [], []
    for item in courses:
        (rec if modes.get(item["code"]) == "recorded" else live).append(cat.display(item))
    return {"live": live, "recorded": rec}


def _report_duration_min(e):
    """v114: teacher ke class report ke actual start/end se class ki asli lambai
    (minutes). Parse na ho ya range ajeeb ho to None — frontend phir sirf 'Done'
    dikhata hai, duration chip nahi."""
    try:
        from teacher_routes import _parse_hhmm
        a = _parse_hhmm(getattr(e, "start_time", None))
        b = _parse_hhmm(getattr(e, "end_time", None))
        if a is None or b is None:
            return None
        d = b - a
        return d if 0 < d <= 720 else None
    except Exception:
        return None


def _student_lecture_links(db, entries):
    """Entries already passed timetable, enrollment, subject and grade checks.
    Resolve the active generation by exact ID and batch, never by name/date.
    """
    if not entries:
        return {}
    from models import Batch
    a = _audience.LectureAudience
    eligible = {e.id: e.batch_id for e in entries
                if e.batch_id and e.archive_gen_id is None and e.status in (None, "", "approved")}
    if not eligible:
        return {}
    rows = (db.query(a.entry_id, a.batch_id, a.lecture_id)
            .join(Lecture, Lecture.id == a.lecture_id)
            .join(Batch, Batch.id == a.batch_id)
            .filter(a.entry_id.in_(eligible), Lecture.is_active.is_(True), _audience.live_batch())
            .order_by(a.lecture_id.desc()))
    out = {}
    for eid, bid, lid in rows:
        if eligible.get(eid) == bid:
            out.setdefault(eid, lid)
    return out


@router.get("/timetable-plan")
def timetable_plan(batch: int = 0, gen: int = 0, db: Session = Depends(get_db), current_user=Depends(get_student)):
    sp = get_student_profile(current_user, db)
    _apply_archive_gen(db, sp, gen, batch)
    # Default to the student's PRIMARY batch when the app didn't pass one, so a multi-batch
    # student never sees a mixed "all batches" timetable (e.g. finished batch + crash course).
    batch = _resolve_student_batch(db, sp, batch)
    from models import TimetableEntry
    from sqlalchemy import or_
    _scope = _subj_scope_for(db, TimetableEntry, sp.subjects or [])
    es = db.query(TimetableEntry).filter(
        TimetableEntry.subject.in_(list(_scope)),
        _tt_batch_filter(db, sp, batch),
        or_(TimetableEntry.status==None, TimetableEntry.status!='pending')
    ).order_by(TimetableEntry.subject, TimetableEntry.chapter, TimetableEntry.entry_date).all()
    # CLASS-WARE FILTER (permanent fix): same-name subjects (English 202 vs 302,
    # Hindi, DEO) ke entries class ke hisaab se alag — Class 12 student ko
    # Class 10 ki timetable entries kabhi NAHI dikhni chahiye.
    import re as _re
    def _cls_norm(x):
        m = _re.search(r"\d+", str(x or ""))
        return m.group(0) if m else ""
    _my_cls = _cls_norm(sp.class_level) or _cls_norm(sp.class_name)
    if _my_cls:
        es = [e for e in es if (not _cls_norm(e.class_name)) or _cls_norm(e.class_name) == _my_cls]
    # lectures linked to timetable entries (notes/DPP + "Mark Done" verification).
    # FIX: pehle Lecture.subject == sp.subjects (EXACT) match hota tha -> agar lecture ka subject
    # string timetable ke subject se thoda alag ho (e.g. "Mathematics" vs "Maths"/canon) to notes
    # link hi nahi hoti thi aur done class pe "Class Notes" button gayab tha. Ab seedha in ENTRIES
    # ke timetable_entry_id se match karte hain (authoritative) — subject string pe depend nahi.
    _ent_ids = [e.id for e in es]
    # Presence flags only. Neither the PDF payloads nor the lecture reports
    # need to travel from the database to render a timetable.
    _lecture_meta = db.query(
        Lecture.id, Lecture.timetable_entry_id, Lecture.subject, Lecture.chapter,
        Lecture.lecture_date, Lecture.class_level,
        (Lecture.pdf_b64.isnot(None) & (Lecture.pdf_b64 != "")).label("has_notes"),
        (Lecture.dpp_b64.isnot(None) & (Lecture.dpp_b64 != "")).label("has_dpp"))
    links = _student_lecture_links(db, es)
    linked_ids = set(links.values())
    lecs = _lecture_meta.filter(
        Lecture.is_active.is_(True),
        or_(Lecture.id.in_(linked_ids),
            _audience.unscoped() & Lecture.timetable_entry_id.in_(_ent_ids))
    ).all() if _ent_ids else []
    by_id = {l.id: l for l in lecs}
    lec_by_tt = {eid: by_id[lid] for eid, lid in links.items() if lid in by_id}
    for l in lecs:
        if l.id not in linked_ids:
            lec_by_tt.setdefault(l.timetable_entry_id, l)
    # FALLBACK (per-batch copies): timetable me har batch ka ALAG entry copy hota hai, par report
    # TEACHER ek hi entry/batch pe submit karta hai -> lecture us EK entry_id se link hoti hai.
    # Doosre batch ke student ka entry id alag hota hai -> direct link miss -> "Class Notes" button
    # gayab (notes unhe Material me to mil jaate the par card pe button nahi aata tha). Isliye jo
    # entries entry_id se link nahi hui, unhe subject+chapter+date se pdf-wali lecture se match karo.
    _need = [e for e in es if e.id not in lec_by_tt]
    if _need:
        _need_subs = list({e.subject for e in _need if e.subject})
        _dates = {e.entry_date for e in _need if e.entry_date}
        _when = Lecture.lecture_date.in_(_dates)
        if any(e.entry_date is None for e in _need):
            _when = or_(_when, Lecture.lecture_date.is_(None))
        # A new scoped lecture may never be recovered by a fuzzy legacy match.
        _fb = _lecture_meta.filter(_when, _audience.unscoped(),
            Lecture.is_active == True, Lecture.pdf_b64.isnot(None),
            Lecture.subject.in_(_need_subs)
        ).all() if _need_subs else []
        def _lk(subj, chap, d):
            return (_subj_norm(subj or ""), str(chap or "").strip().lower(), (str(d) if d else ""))
        _fidx = {}
        for l in _fb:
            if _my_cls and _class_digits(l.class_level) not in ("", _my_cls):
                continue
            _fidx.setdefault(_lk(l.subject, l.chapter, l.lecture_date), l)
        for e in _need:
            l = _fidx.get(_lk(e.subject, e.chapter, e.entry_date))
            if l:
                lec_by_tt[e.id] = l
                lecs.append(l)
    my_verif = {}
    if lecs:
        lec_ids = {l.id for l in lecs}
        for v in db.query(LectureVerification).filter(
                LectureVerification.student_id == sp.id,
                LectureVerification.lecture_id.in_(lec_ids)).all():
            my_verif[v.lecture_id] = v
    # TEST entries -> matching test (exam) exist karta hai? student ko "Open Test" tabhi dikhega.
    def _chn(x):
        return _re.sub(r"[^a-z0-9]+", "", str(x or "").lower())
    _test_ents = [e for e in es if _audience.timetable_test_slot(e) or getattr(e, "linked_test_id", None)]
    _test_starts = {}
    _linked = {getattr(e, "linked_test_id", None) for e in _test_ents} - {None}
    if _linked:
        from models import Exam as _Exam
        _test_starts.update(dict(db.query(_Exam.id, _Exam.scheduled_at).filter(_Exam.id.in_(_linked)).all()))
    _exam_idx = []
    if _test_ents:
        from models import Exam as _Exam
        _esubs = list({e.subject for e in _test_ents if e.subject})
        _exs = db.query(_Exam.id, _Exam.subject, _Exam.class_name, _Exam.chapter,
                        _Exam.scheduled_at, _Exam.created_at).filter(
            _Exam.is_active == True, _Exam.subject.in_(_esubs),
            _exam_batch_filter(db, sp, batch)).all() if _esubs else []  # noqa: E712
        for x in _exs:
            xd = (x.scheduled_at.date() if x.scheduled_at else (x.created_at.date() if x.created_at else None))
            _test_starts[x.id] = x.scheduled_at
            _exam_idx.append((_subj_norm(x.subject or ""), _cls_norm(x.class_name or ""), xd, _chn(x.chapter or ""), x.id))

    def _match_test(e):
        # EXPLICIT link sabse pehle — teacher ne khud is slot ko test se joda hai (deterministic).
        lt = getattr(e, "linked_test_id", None)
        if lt:
            return lt
        esn = _subj_norm(e.subject or "")
        ecls = _cls_norm(e.class_name or "")
        ech = _chn(e.chapter or "")
        for (xsn, xcls, xd, xch, xid) in _exam_idx:
            if xsn != esn:
                continue
            if ecls and xcls and ecls != xcls:
                continue
            if (xd is not None and e.entry_date is not None and xd == e.entry_date) or (ech and xch and (ech in xch or xch in ech)):
                return xid
        return None
    def _test_start_ms(slot):
        start = _test_starts.get(_match_test(slot)) if slot in _test_ents else None
        return _ep.ms(start) if start else None
    # teacher naam ek hi query me (per-entry query = N+1 slow tha)
    from models import TeacherProfile, User as _User
    _tmap, _tphotos = {}, {}
    _tids = {e.teacher_id for e in es if e.teacher_id}
    if _tids:
        for _tid, _un, _photo in db.query(
                TeacherProfile.id, _User.name,
                TeacherProfile.photo_b64.isnot(None) & (TeacherProfile.photo_b64 != "")
        ).join(_User, TeacherProfile.user_id == _User.id).filter(TeacherProfile.id.in_(_tids)):
            _tmap[_tid] = _un or ""
            _tphotos[_tid] = bool(_photo)
    result = []
    for e in es:
        tname = _tmap.get(e.teacher_id, "") if e.teacher_id else ""
        lec = lec_by_tt.get(e.id)
        verif_status = None
        cooling = False
        if lec:
            v = my_verif.get(lec.id)
            verif_status = (v.status if v else "pending")
            cooling = bool(v and v.cooldown_until and v.cooldown_until > datetime.utcnow())
        result.append({
            "id": e.id, "subject": _scope.get(e.subject, e.subject), "class_name": e.class_name,
            "chapter": e.chapter, "part": e.part,
            "date": str(e.entry_date) if e.entry_date else None,
            "day": e.day, "time": clock_display(getattr(e,"time_text",None)),
            "type": getattr(e,"entry_type",None) or "chapter",
            "youtube_link": getattr(e, "youtube_link", None) or "",
            "teacher_id": e.teacher_id, "teacher_name": tname,
            "has_teacher_photo": _tphotos.get(e.teacher_id, False),
            "lecture_id": (lec.id if lec else None),
            "has_notes": bool(lec and lec.has_notes),
            "has_dpp": bool(lec and lec.has_dpp),
            "class_done": bool(e.completed or lec),
            "is_test": (_audience.timetable_test_slot(e) or bool(getattr(e, "linked_test_id", None))),
            "test_start_ms": _test_start_ms(e),
            "test_id": (_match_test(e) if (_audience.timetable_test_slot(e) or getattr(e, "linked_test_id", None)) else None),
            # v114: report ke asli start/end + duration — student dashboard ab
            # auto 90-min Done nahi dikhata; report aane par Done + asli minutes.
            "start_time": (clock_display(e.start_time) if e.completed else None),
            "end_time": (clock_display(e.end_time) if e.completed else None),
            "duration_min": (_report_duration_min(e) if e.completed else None),
            "verif_status": verif_status, "cooling": cooling,
        })
    return result

# ===== STUDY MATERIAL (download from DB) =====
@router.get("/question-bank")
def student_question_bank(db: Session = Depends(get_db), current_user=Depends(get_student)):
    from models import Material
    ms = db.query(Material.id, Material.title, Material.category, Material.medium, Material.subject,
                  Material.external_link, Material.filename, Material.created_at,
                  (Material.content_b64.isnot(None) & (Material.content_b64 != "")).label("has_file")
                  ).filter(Material.is_global == True).order_by(Material.created_at.desc()).all()
    return [{"id": m.id, "title": m.title, "category": m.category, "medium": m.medium or "English",
             "subject": m.subject, "has_file": bool(m.has_file), "external_link": m.external_link,
             "filename": m.filename, "date": str(m.created_at)[:10]} for m in ms]

def _log_material(db, mid, student_id, action):
    """Track student view/download. Views deduped per student; downloads counted each time."""
    try:
        from models import MaterialView
        if action == "view":
            ex = db.query(MaterialView).filter(MaterialView.material_id == mid,
                MaterialView.student_id == student_id, MaterialView.action == "view").first()
            if ex:
                return
        db.add(MaterialView(material_id=mid, student_id=student_id, action=action))
        db.commit()
    except Exception:
        db.rollback()

def _grade_materials(db, sp, rows, *, scoped_only=False):
    """Match the class correction used by the dashboard and materials-v2.
    Keep legacy untagged material visible. Resolve the catalog once per list.
    """
    grade = _class_digits(getattr(sp, "class_level", "")) or _class_digits(getattr(sp, "class_name", ""))
    if not rows or not grade:
        return rows
    from teacher_routes import _subj_class_digits
    catalog = _learning_subject_classes(db)
    official = {}
    out = []
    for m in rows:
        if scoped_only and (m.batch_id is None or m.is_global):
            if m.material_type != "dpp" or _class_digits(m.class_name) in ("", grade):
                out.append(m)
            continue
        key = _subj_norm(m.subject)
        if key not in official:
            official[key] = _subj_class_digits(db, m.subject, admin_classes=catalog)
        level = official[key] or _class_digits(m.class_name)
        if not level or level == grade:
            out.append(m)
    return out


def _require_material_batch(db, sp, m):
    """Apply the same batch and grade checks to files and answer uploads."""
    if m.material_type == "answer":
        if m.student_id != sp.id:
            raise HTTPException(404, "Not found")
        return
    if m.batch_id is None or m.is_global or m.material_type not in ("notes", "dpp", "other", "test"):
        return
    from models import Batch, BatchArchive
    valid = (m.batch_id in _enrolled_batches_ordered(db, sp)
             and db.query(Batch.id).filter(Batch.id == m.batch_id, _audience.live_batch()).first()
             and _subj_norm(m.subject) in {_subj_norm(x) for x in (sp.subjects or [])}
             and _grade_materials(db, sp, [m]))
    if valid and m.archive_gen_id is not None:
        valid = db.query(BatchArchive.id).filter(
            BatchArchive.id == m.archive_gen_id, BatchArchive.batch_id == m.batch_id,
            BatchArchive.student_visible.is_(True), BatchArchive.restored_at.is_(None)).first()
    if not valid:
        raise HTTPException(404, "Not found")


@router.get("/material/{mid}/view")
def student_material_view(mid: int, db: Session = Depends(get_db), current_user=Depends(get_student)):
    import base64
    from fastapi import Response
    from models import Material
    m = db.query(Material).options(defer(Material.content_b64)).filter(Material.id == mid).first()
    if not m:
        raise HTTPException(status_code=404, detail="Not found")
    sp = get_student_profile(current_user, db)
    _require_material_batch(db, sp, m)
    if not m.content_b64:
        raise HTTPException(status_code=404, detail="Not found")
    _log_material(db, mid, sp.id, "view")
    return __import__("r2_storage").proxy_response(m.content_b64, "application/pdf", _hsafe(m.filename or "file.pdf"), False, sniff=True)

def _learning_subject_classes(db):
    """Match the teacher's class correction without scanning the catalog per subject."""
    from teacher_routes import _subj_norm as normalize
    from models import AvailableSubject
    levels = {}
    for name, level in db.query(AvailableSubject.name, AvailableSubject.class_level).filter(
            AvailableSubject.is_active == True):
        level = str(level or "").strip()
        if level in ("10", "12"):
            levels.setdefault(normalize(name), set()).add(level)
    return levels


@router.get("/materials-v2")
def student_materials_v2(batch: int = 0, gen: int = 0, db: Session = Depends(get_db), current_user=Depends(get_student)):
    from models import Material
    from sqlalchemy import or_ as _or
    sp = get_student_profile(current_user, db)
    _apply_archive_gen(db, sp, gen, batch)
    _ensure_batch_cols(db)
    batch = _resolve_student_batch(db, sp, batch)
    subs = _sel_batch_subjects(db, sp, batch)
    _q = db.query(Material).options(defer(Material.content_b64)).filter(
        Material.subject.in_(list(_subj_scope_for(db, Material, subs))),
        _mat_batch_filter(db, sp, batch),
        Material.material_type.in_(["notes", "dpp", "other"]))
    ms = _q.order_by(Material.subject, Material.chapter, Material.created_at.desc()).all()
    # Same-naam subject (Class 10 & 12) ho to sirf apni class ka material dikhe
    # (material pe class tag nahi hai to sabko dikhta hai — backward compatible)
    # v123: single-class subject (Social Science=10) ka purana galat-tagged material
    # bhi sahi students ko dikhe — effective class = official class (read-time heal).
    out = []
    for m in _grade_materials(db, sp, ms):
        # date = UTC day (backward compat). date_ist = IST day — "New for you" home section
        # ab IST ke hisaab se "aaj" ka naya material filter karta hai (UTC se off-by-one na ho).
        _dist = None
        try:
            if m.created_at:
                _dist = str((m.created_at + timedelta(hours=5, minutes=30)).date())
        except Exception:
            _dist = None
        out.append({"id": m.id, "subject": m.subject, "chapter": m.chapter, "type": m.material_type,
                    "category": m.category, "title": m.title, "teacher_name": m.teacher_name,
                    "part": getattr(m, "part", "") or "",
                    "class_name": getattr(m, "class_name", "") or "",
                    "filename": m.filename, "date": str(m.created_at)[:10],
                    "date_ist": _dist or str(m.created_at)[:10]})
    return out

@router.get("/material/{mid}/dl-url")
def student_material_dl_url(mid: int, db: Session = Depends(get_db), current_user=Depends(get_student)):
    """Material ka DIRECT R2 public URL (agar content_b64 http URL hai). App ke WebView me
    same-origin download par SPA (index.html) mil jaata tha — external R2 domain se direct
    download us problem ko bypass karta hai. content_b64 poora load na ho isliye sirf prefix."""
    from models import Material
    from sqlalchemy import func
    row = db.query(Material.id, Material.filename, Material.batch_id, Material.is_global,
                   Material.archive_gen_id, Material.material_type, Material.subject, Material.class_name,
                   Material.student_id,
                   func.substr(Material.content_b64, 1, 600).label("head")).filter(Material.id == mid).first()
    if not row:
        raise HTTPException(status_code=404, detail="Not found")
    _require_material_batch(db, get_student_profile(current_user, db), row)
    head = (row.head or "")
    url = head.strip() if len(head) < 600 and head.strip().lower().startswith(("http://", "https://")) else None
    return {"url": url, "filename": _hsafe(row.filename or "file.pdf")}


@router.get("/material/{mid}/download")
def student_download(mid: int, db: Session = Depends(get_db), current_user=Depends(get_student)):
    import base64
    from fastapi import Response
    from models import Material
    m = db.query(Material).options(defer(Material.content_b64)).filter(Material.id == mid).first()
    if not m: raise HTTPException(status_code=404, detail="Not found")
    sp = get_student_profile(current_user, db)
    _require_material_batch(db, sp, m)
    _log_material(db, mid, sp.id, "download")
    return __import__("r2_storage").proxy_response(m.content_b64, "application/pdf", _hsafe(m.filename or "file.pdf"), True, sniff=True)


# ===== STUDENT: DOWNLOADS HISTORY (app Downloads section + share) =====
_DL_KINDS = ("material", "lecture_notes", "lecture_dpp", "dpp")

@router.post("/downloads/track")
def student_track_download(payload: dict = Body(...), db: Session = Depends(get_db),
                           current_user=Depends(get_student)):
    """Student ne kuch download kiya -> history me upsert (ek (kind,ref,sub) ki ek hi row;
    dobara download -> sirf timestamp update). Best-effort; fail ho to download block na ho."""
    from models import StudentDownload
    try:
        sp = get_student_profile(current_user, db)
        kind = str(payload.get("kind") or "").strip()
        if kind not in _DL_KINDS:
            return {"ok": False}
        try:
            ref_id = int(payload.get("ref_id"))
        except Exception:
            return {"ok": False}
        sub = (str(payload.get("sub_kind") or "").strip() or None)
        title = (str(payload.get("title") or "").strip() or "Download")[:300]
        filename = (str(payload.get("filename") or "file.pdf").strip() or "file.pdf")[:250]
        row = db.query(StudentDownload).filter(
            StudentDownload.student_id == sp.id, StudentDownload.kind == kind,
            StudentDownload.ref_id == ref_id,
            (StudentDownload.sub_kind == sub) if sub is not None else StudentDownload.sub_kind.is_(None)
        ).first()
        if row:
            row.title = title
            row.filename = filename
            row.updated_at = datetime.now()
        else:
            db.add(StudentDownload(student_id=sp.id, kind=kind, ref_id=ref_id, sub_kind=sub,
                                   title=title, filename=filename))
        db.commit()
        return {"ok": True}
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass
        return {"ok": False}


@router.get("/downloads")
def student_downloads(db: Session = Depends(get_db), current_user=Depends(get_student)):
    from models import StudentDownload
    sp = get_student_profile(current_user, db)
    rows = (db.query(StudentDownload)
            .filter(StudentDownload.student_id == sp.id)
            .order_by(StudentDownload.updated_at.desc())
            .limit(200).all())
    out = []
    for r in rows:
        out.append({"id": r.id, "kind": r.kind, "ref_id": r.ref_id, "sub_kind": r.sub_kind or "",
                    "title": r.title or "Download", "filename": r.filename or "file.pdf",
                    "at": str(r.updated_at or r.created_at or "")[:19]})
    return {"downloads": out}


@router.delete("/downloads/{dl_id}")
def student_download_delete(dl_id: int, db: Session = Depends(get_db),
                            current_user=Depends(get_student)):
    from models import StudentDownload
    sp = get_student_profile(current_user, db)
    r = db.query(StudentDownload).filter(StudentDownload.id == dl_id,
                                         StudentDownload.student_id == sp.id).first()
    if r:
        db.delete(r)
        db.commit()
    return {"ok": True}


# ===== STUDENT: DPP / TEST LIST (download + submit) =====
def _my_submission(db, sp, parent_id):
    from models import Material
    return db.query(Material).options(defer(Material.content_b64)).filter(
        Material.material_type == "answer", Material.parent_id == parent_id,
        Material.student_id == sp.id).first()


def _submission_index(db, sp, materials):
    """Answer metadata in one query, with a stable choice for legacy duplicates."""
    from models import Material
    if not materials:
        return {}
    rows = db.query(Material.parent_id, Material.id, Material.marks).filter(
        Material.material_type == "answer", Material.student_id == sp.id,
        Material.parent_id.in_([m.id for m in materials])).order_by(Material.id).all()
    by_parent = {}
    for row in rows:
        by_parent.setdefault(row.parent_id, row)
    return by_parent

@router.get("/dpp-list")
def student_dpp_list(batch: int = 0, gen: int = 0, db: Session = Depends(get_db), current_user=Depends(get_student)):
    from models import Material
    sp = get_student_profile(current_user, db)
    _apply_archive_gen(db, sp, gen, batch)
    _ensure_batch_cols(db)
    batch = _resolve_student_batch(db, sp, batch)
    subs = _sel_batch_subjects(db, sp, batch)
    ms = db.query(Material).options(defer(Material.content_b64)).filter(Material.subject.in_(list(_subj_scope_for(db, Material, subs))),
                                   _mat_batch_filter(db, sp, batch),
                                   Material.material_type == "dpp").order_by(Material.created_at.desc()).all()
    ms = _grade_materials(db, sp, ms, scoped_only=True)
    submitted = _submission_index(db, sp, ms)
    out = []
    for m in ms:
        sub = submitted.get(m.id)
        out.append({"id": m.id, "subject": m.subject, "chapter": m.chapter, "title": m.title,
                    "teacher_name": m.teacher_name, "date": str(m.created_at)[:10],
                    "submitted": bool(sub), "submission_id": sub.id if sub else None, "marks": sub.marks if sub else None})
    return out

@router.get("/tests-list")
def student_tests_list(batch: int = 0, gen: int = 0, db: Session = Depends(get_db), current_user=Depends(get_student)):
    from models import Material
    sp = get_student_profile(current_user, db)
    _apply_archive_gen(db, sp, gen, batch)
    _ensure_batch_cols(db)
    batch = _resolve_student_batch(db, sp, batch)
    subs = _sel_batch_subjects(db, sp, batch)
    ms = db.query(Material).options(defer(Material.content_b64)).filter(Material.subject.in_(subs),
                                   _mat_batch_filter(db, sp, batch),
                                   Material.material_type == "test").order_by(Material.created_at.desc()).all()
    ms = _grade_materials(db, sp, ms, scoped_only=True)
    submitted = _submission_index(db, sp, ms)
    out = []
    for m in ms:
        sub = submitted.get(m.id)
        out.append({"id": m.id, "subject": m.subject, "chapter": m.chapter, "title": m.title,
                    "teacher_name": m.teacher_name, "duration_min": m.duration_min,
                    "date": str(m.created_at)[:10],
                    "submitted": bool(sub), "submission_id": sub.id if sub else None, "marks": sub.marks if sub else None})
    return out

@router.post("/submit-answer")
def submit_answer(
    file: UploadFile = File(...),
    parent_id: int = Form(...),
    background_tasks: BackgroundTasks = None,
    db: Session = Depends(get_db),
    current_user=Depends(get_student)
):
    import base64
    from models import Material
    sp = get_student_profile(current_user, db)
    parent = db.query(Material).options(defer(Material.content_b64)).filter(Material.id == parent_id).first()
    if not parent or parent.material_type not in ("test", "dpp"):
        raise HTTPException(status_code=404, detail="Item not found")
    _require_material_batch(db, sp, parent)
    raw = file.file.read(20 * 1024 * 1024 + 1)
    if len(raw) > 20 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="File is larger than 20MB")
    # Complete external I/O before acquiring any write locks for a resubmit.
    import r2_storage
    stored = r2_storage.store_file_value(r2_storage.new_key("answers", file.filename), raw, "application/pdf")
    old = _my_submission(db, sp, parent_id)
    if old:
        db.delete(old); db.flush()
    m = Material(
        teacher_id=parent.teacher_id, teacher_name=parent.teacher_name,
        subject=parent.subject, chapter=parent.chapter,
        material_type="answer", title=f"{current_user.name} - {parent.title}",
        filename=file.filename, content_b64=stored,
        parent_id=parent_id, student_id=sp.id, student_name=current_user.name
    )
    db.add(m); db.commit(); db.refresh(m)
    # gamification: reward the submission (XP + streak + activity)
    try:
        _award_xp(db, sp.id, _XP_DPP, "dpp", "Submitted DPP: %s" % (parent.title or parent.subject or ""))
        db.commit()
    except Exception:
        db.rollback()
    # notify the teacher AFTER responding (background) so the student's upload
    # returns instantly instead of waiting on the notification write
    if background_tasks is not None and parent.teacher_id:
        background_tasks.add_task(
            _notify_submission, parent.teacher_id, parent.subject or "",
            parent.title or "", current_user.name)
    return {"id": m.id, "message": "Submitted! Thank you 🎉"}


def _notify_submission(teacher_id, subject, title, student_name, ref=None):
    """Runs after the response is sent - notifies the teacher of a new submission.
    ref = DPP pack id (DppPack flow) -> notification click teacher ko SEEDHA us DPP par le
    jaata hai. Material/test flow ref=None bhejta hai -> section-level fallback (purana behaviour)."""
    from database import SessionLocal
    from models import TeacherProfile
    db = SessionLocal()
    try:
        tp = db.query(TeacherProfile).filter(TeacherProfile.id == teacher_id).first()
        if tp and tp.user:
            notify(db, tp.user_id, "📥 Submission: %s" % subject,
                   "%s submitted an answer for %s." % (student_name, title), "submission", ref=ref)
            db.commit()
    except Exception:
        db.rollback()
    finally:
        db.close()

# ===== STUDENT: OWN PHOTO + KNOW YOUR TEACHER =====
@router.post("/photo")
def student_set_photo(file: UploadFile = File(...), db: Session = Depends(get_db), current_user=Depends(get_student)):
    import base64
    sp = get_student_profile(current_user, db)
    raw = file.file.read(5 * 1024 * 1024 + 1)
    if len(raw) > 5 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="Photo is larger than 5MB")
    import r2_storage as R2
    sp.photo_b64 = R2.store_photo_value("photos/student/%d.jpg" % sp.id, raw, file.content_type)
    db.commit()
    return {"message": "Profile photo set!"}

@router.get("/my-photo")
def student_my_photo(db: Session = Depends(get_db), current_user=Depends(get_student)):
    import base64
    from fastapi import Response
    sp = get_student_profile(current_user, db)
    if not sp.photo_b64:
        raise HTTPException(status_code=404, detail="No photo")
    photo = sp.photo_b64
    db.rollback()  # End this read before fetching the photo from remote storage.
    resp = __import__("r2_storage").photo_response(photo)
    # v165: same-for-everyone URL (user resolved from token) -> never let the browser
    # cache it, else the next user on the same browser sees the previous user's photo.
    try:
        resp.headers["Cache-Control"] = "no-store, private, max-age=0"
        resp.headers["Vary"] = "Authorization"
    except Exception:
        pass
    return resp

def _has_student_photo(db, sid):
    # The profile endpoint needs a yes/no flag, never the full image bytes.
    from sqlalchemy import func
    return bool(db.query(func.length(StudentProfile.photo_b64)).filter(StudentProfile.id == sid).scalar())


@router.get("/has-photo")
def student_has_photo(db: Session = Depends(get_db), current_user=Depends(get_student)):
    sp = get_student_profile(current_user, db)
    return {"has_photo": _has_student_photo(db, sp.id)}

# Set by main after faculty tables are ready. Keep the legacy read-only
# directory for upgrades where a companion file is still missing.
faculty_api = None

@router.get("/my-teachers")
def student_my_teachers(db: Session = Depends(get_db), current_user=Depends(get_student)):
    """Know Your Teacher — student ke subjects ke teachers (photo + name + subject)."""
    from models import TeacherProfile
    sp = get_student_profile(current_user, db)
    if faculty_api:
        return faculty_api.my_teachers(db, sp)
    subs = sp.subjects or []
    out = []
    seen = set()
    # One directory scan for all subjects. Avoid transferring photos or loading
    # the associated user separately for every match.
    candidates = db.query(
        TeacherProfile.id, TeacherProfile.subjects, TeacherProfile.subject_classes,
        TeacherProfile.gender, User.name, User.id.label("uid"),
        (TeacherProfile.photo_b64.isnot(None) & (TeacherProfile.photo_b64 != "")).label("has_photo")
    ).outerjoin(User, TeacherProfile.user_id == User.id).order_by(TeacherProfile.id).all() if subs else []
    for s in subs:
        tp = _teacher_for_subject(db, s, _student_cls(sp), candidates=candidates)
        if tp and tp.uid is not None:
            key = (tp.id, s)
            if key in seen:
                continue
            seen.add(key)
            out.append({"teacher_id": tp.id, "name": tp.name, "subject": s,
                        "has_photo": bool(tp.has_photo),
                        "suffix": "Ma'am" if (tp.gender or "").lower() == "female" else "Sir"})
    return out

@router.get("/teacher/{tid}/photo")
def student_teacher_photo(tid: int, db: Session = Depends(get_db), current_user=Depends(get_student)):
    import base64
    from fastapi import Response
    from models import TeacherProfile
    tp = db.query(TeacherProfile).filter(TeacherProfile.id == tid).first()
    if not tp or not tp.photo_b64:
        raise HTTPException(status_code=404, detail="No photo")
    photo = tp.photo_b64
    db.rollback()
    return __import__("r2_storage").photo_response(photo)

# ===== LIVE PRESENCE: student heartbeat =====
@router.post("/ping")
def student_ping(db: Session = Depends(get_db), current_user=Depends(get_student)):
    sp = get_student_profile(current_user, db)
    now = datetime.now()
    if not sp.last_seen or (now - sp.last_seen) > timedelta(minutes=5):
        sp.session_start = now
    sp.last_seen = now
    db.commit()
    return {"ok": True}


# ===================== EXAM / TEST ENGINE (student) =====================
def _exam_save_results(db, att, results):
    for r in results:
        db.add(ExamResult(attempt_id=att.id, q_no=r["q_no"],
               marks_awarded=r["marks"], max_marks=r["max"], remark=r.get("remark", "")))

def _exam_verdict(awarded, total):
    if not total:
        return "Good"
    p = awarded / total * 100
    return "Excellent" if p >= 80 else ("Good" if p >= 50 else "Needs Improvement")

def _exam_verdict_line(verdict, teacher):
    if verdict == "Excellent":
        return "Excellent work! Keep it up. \u2014 %s" % teacher
    if verdict == "Good":
        return "Good effort. A little more practice will help. \u2014 %s" % teacher
    return "This needs improvement. Please revise and try again. \u2014 %s" % teacher

def _exam_thankyou(teacher):
    return "Thank you for submitting your test. Your answers have been received. \u2014 %s" % teacher


def _fmt_marks(v):
    try:
        return ("%g" % float(v))
    except Exception:
        return str(v)


def _notify_exam_result(db, att, ex):
    """Create a student notification when a test result becomes available."""
    try:
        sp = db.query(StudentProfile).filter(StudentProfile.id == att.student_id).first()
        if sp and sp.user_id:
            db.add(Notification(
                user_id=sp.user_id,
                title="Result ready: %s" % (ex.title or "Test"),
                message="Your test has been checked. You scored %s/%s. Tap to view your result and download your answer sheet."
                        % (_fmt_marks(att.total_awarded), ex.total_marks),
                notif_type="exam_result"))
    except Exception:
        pass


import threading as _threading
# AI grading (Gemini) background tasks concurrency bound — DB pool na khaayein. Max 2.
_AI_BG_SEM = _threading.Semaphore(2)

# On-demand Hindi translation ko student ke request se HATA diya: pehle student jab Hindi
# test kholta tha to Gemini translation uski DB connection ko minute-bhar hold karti thi ->
# QueuePool drain. Ab background me (connection release karke) hota hai; ek exam ke liye ek
# hi baar (dedup), aur student ko abhi jo hai wo dikhta hai, agle open par Hindi.
_HINDI_KICKED = set()


def _kick_exam_hindi(ex_id, qs):
    try:
        if not any(not (getattr(q, "question_text_hi", "") or "").strip() for q in (qs or [])):
            return  # sab already translated
        if ex_id in _HINDI_KICKED:
            return  # already background me chal raha
        _HINDI_KICKED.add(ex_id)
        from teacher_routes import _bg_translate_exam

        def _run():
            try:
                _bg_translate_exam(ex_id)
            finally:
                _HINDI_KICKED.discard(ex_id)
        _threading.Thread(target=_run, daemon=True).start()
    except Exception:
        try:
            _HINDI_KICKED.discard(ex_id)
        except Exception:
            pass


def _bg_grade_attempt(attempt_id, mime_type="image/jpeg"):
    """Runs AFTER the response is sent (FastAPI BackgroundTasks) so the upload stays
    fast. Grades the handwritten sheet, saves marks, and notifies the student."""
    from database import SessionLocal
    _AI_BG_SEM.acquire()   # concurrency bound: AI grading DB pool na thoke
    db = SessionLocal()
    try:
        att = db.query(ExamAttempt).filter(ExamAttempt.id == attempt_id).first()
        if not att or att.status == "graded":
            return
        ex = db.query(Exam).filter(Exam.id == att.exam_id).first()
        if not ex:
            return
        qs = db.query(ExamQuestion).filter(ExamQuestion.exam_id == ex.id).order_by(ExamQuestion.q_no).all()
        results, total, feedback, verdict = grading.grade_subjective(qs, att.answer_image_b64 or "", mime_type)
        if results is None:
            # Could not grade (e.g. AI busy) - leave as 'grading'; teacher can grade/retry.
            return
        teacher = ex.teacher_name or "your teacher"
        db.query(ExamResult).filter(ExamResult.attempt_id == att.id).delete()
        for r in results:
            db.add(ExamResult(attempt_id=att.id, q_no=r["q_no"], marks_awarded=r["marks"],
                              max_marks=r["max"], remark=r.get("remark", "")))
        att.total_awarded = total
        att.status = "graded"
        att.graded_at = datetime.utcnow()
        att.verdict = verdict or _exam_verdict(total, ex.total_marks)
        att.overall_feedback = feedback or _exam_verdict_line(att.verdict, teacher)
        _notify_exam_result(db, att, ex)
        db.commit()
    except Exception:
        db.rollback()
    finally:
        db.close()
        try:
            _AI_BG_SEM.release()
        except Exception:
            pass

# ---- exam engine: lazy column migration (same as teacher side) ----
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
    ]
    for group in stmts:
        for st in group:
            try:
                db.execute(_text(st))
                db.commit()
                break
            except Exception:
                db.rollback()
    _EXAM_COLS_READY = True


try:
    import subjects_registry as _SR
except Exception:
    _SR = None

def _subj_norm(s):
    """Subject matching key — NIOS canonical registry se ('PHYSICS'=='Physics',
    'SCIENCE'=='Science and Technology', 'Data Entry Op (229)'=='Data Entry Operations')."""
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
    if _SR is not None:
        try:
            return _SR.canon_display(s)
        except Exception:
            pass
    return s


def _subj_scope_for(db, model, subjects):
    """Assigned subjects + DB me stored variants ka map: {stored: canonical}."""
    scope, norm = {}, {}
    for s in subjects or []:
        n = _subj_norm(s)
        if n:
            norm[n] = _subj_canon(s)
            scope[s] = _subj_canon(s)
    if not norm:
        return scope
    try:
        for (v,) in db.query(model.subject).distinct().all():
            if v and v not in scope and _subj_norm(v) in norm:
                scope[v] = norm[_subj_norm(v)]
    except Exception:
        pass
    return scope


def _class_digits(x):
    """'Class 10' / '10th' / 'X' -> '10'; 'Class 12' / 'XII' -> '12'; else ''."""
    import re as _re
    s = str(x or "").strip().lower()
    if not s:
        return ""
    m = _re.search(r"\d+", s)
    if m:
        return m.group(0)
    if _re.search(r"\bxii\b|sr\.?\s*secondary|senior\s*secondary", s):
        return "12"
    if _re.search(r"\bx\b", s) or ("secondary" in s and "senior" not in s and "sr" not in s):
        return "10"
    return ""


def _student_exam_cards(db, sp, batch):
    """Shared by Test Center and Progress. Fetch only metadata, never PDF or answer bytes."""
    my_cls = _class_digits(getattr(sp, "class_level", "")) or _class_digits(sp.class_name)
    rows = db.query(
        Exam.id, Exam.subject, Exam.title, Exam.chapter, Exam.class_name, Exam.test_type,
        Exam.medium, Exam.total_marks, Exam.duration_min, Exam.teacher_id, Exam.teacher_name,
        Exam.scheduled_at, Exam.batch_id, Exam.copy_group, Exam.q_count,
        (Exam.q_pdf != "").label("has_paper"), (Exam.s_pdf != "").label("has_solution")
    ).filter(Exam.is_active == True, _exam_visible_filter(db, sp, batch)).order_by(
        Exam.created_at.desc(), Exam.id.desc()).all()
    rows = [e for e in rows if not my_cls or _class_digits(e.class_name) in ("", my_cls)]
    if not rows:
        return [], {}
    attempts = {}
    for att in db.query(
        ExamAttempt.id, ExamAttempt.exam_id, ExamAttempt.status, ExamAttempt.total_awarded,
        ExamAttempt.reupload_allowed, ExamAttempt.reupload_remark
    ).filter(ExamAttempt.student_id == sp.id, ExamAttempt.exam_id.in_([e.id for e in rows])
    ).order_by(ExamAttempt.submitted_at.desc(), ExamAttempt.id.desc()).all():
        attempts.setdefault(att.exam_id, att)
    # Preserve existing preference for attempted, then own-batch copies. A
    # deliberately independent copy_group never merges with its original.
    mine = set(_mine_batch_ids_expanded(db, sp, batch))
    boards = _ep.board_ids(db, [e.id for e in rows])
    selected = {}
    for e in rows:
        key = f"{e.teacher_id}:{e.test_type}:{e.total_marks}:" + _exam_sig_local(e) + _ep.group(e, e.id in boards)
        previous = selected.get(key)
        if previous is None or (previous.id not in attempts and
                (e.id in attempts or (e.batch_id in mine and previous.batch_id not in mine))):
            selected[key] = e
    return list(selected.values()), attempts


def _valid_mcq_answers(questions, answers):
    """Preserve the exact stored option text, including Unicode powers and zero."""
    if not isinstance(answers, dict):
        return {}
    return {str(q.q_no): answers[str(q.q_no)] for q in questions
            if isinstance(answers.get(str(q.q_no)), str) and answers[str(q.q_no)].strip()
            and (not q.options or answers[str(q.q_no)] in [str(o) for o in q.options])}


def _exam_drafts(db, student_id, exams, attempts, now):
    """Only check options when a visible test has a non-empty saved draft.
    Both reads are batched and never load PDF bytes or answer keys."""
    from sqlalchemy import func
    candidates = [e.id for e in exams if e.test_type == "mcq"
                  and (not e.scheduled_at or now >= e.scheduled_at)
                  and (e.id not in attempts or attempts[e.id].reupload_allowed)]
    if not candidates:
        return {}
    latest = db.query(func.max(ExamSession.id)).filter(
        ExamSession.student_id == student_id, ExamSession.exam_id.in_(candidates)
    ).group_by(ExamSession.exam_id)
    saved = {row.exam_id: row for row in db.query(
        ExamSession.exam_id, ExamSession.expires_at, ExamSession.answers
    ).filter(ExamSession.id.in_(latest), ExamSession.submitted.is_(False)) if row.answers}
    if not saved:
        return {}
    questions = {}
    for row in db.query(ExamQuestion.exam_id, ExamQuestion.q_no, ExamQuestion.options).filter(
            ExamQuestion.exam_id.in_(list(saved))):
        questions.setdefault(row.exam_id, []).append(row)
    return {eid: row.expires_at for eid, row in saved.items()
            if _valid_mcq_answers(questions.get(eid, ()), row.answers)}


@router.get("/exams")
def student_exams(batch: int = 0, gen: int = 0, db: Session = Depends(get_db), current_user=Depends(get_student)):
    _ensure_exam_columns(db)
    sp = get_student_profile(current_user, db)
    _apply_archive_gen(db, sp, gen, batch)
    _ensure_batch_cols(db)
    batch = _resolve_student_batch(db, sp, batch)
    rows, _att_map = _student_exam_cards(db, sp, batch)
    if not rows:
        return []
    from sqlalchemy import func as _func, case as _case, or_ as _or
    _eids = [e.id for e in rows]
    boards = _ep.board_ids(db, _eids)
    now = ist_now()
    drafts = _exam_drafts(db, sp.id, rows, _att_map, now)
    late = _ep.late_map(db, [a.id for a in _att_map.values()])
    graded_map = dict(db.query(ExamAttempt.exam_id, _func.count(ExamAttempt.id))
                      .filter(ExamAttempt.status == "graded", ExamAttempt.exam_id.in_(_eids))
                      .group_by(ExamAttempt.exam_id).all())
    has_answer = _or(ExamQuestion.model_answer != "", ExamQuestion.correct_option != "",
                     ExamQuestion.explanation != "")
    stats = {eid: (count, bool(has_sol)) for eid, count, has_sol in db.query(
        ExamQuestion.exam_id, _func.count(ExamQuestion.id),
        _func.max(_case((has_answer, 1), else_=0))
    ).filter(ExamQuestion.exam_id.in_(_eids)).group_by(ExamQuestion.exam_id).all()}
    out = []
    for e in rows:
        att = _att_map.get(e.id)
        nq, has_sol = stats.get(e.id, (0, False))
        _is_pdf = bool(e.has_paper)
        if _is_pdf:
            nq = e.q_count or nq
        _scheduled = getattr(e, "scheduled_at", None) is not None
        board = e.id in boards
        _exp = bool(not board and _scheduled and now >= _ep.due(e))
        _submitted = bool(att and att.status in ("pending", "grading", "marking", "graded"))
        resumable = e.id in drafts
        expired_draft = bool(resumable and not board and (
            (_exp and not (att and att.reupload_allowed)) or (drafts[e.id] and now >= drafts[e.id])))
        # The solution viewer uses the same question payload as the player.
        _can_sol = bool(not expired_draft and not (att and att.reupload_allowed)
                         and (_exp or ((board or not _scheduled) and _submitted)))
        _has_sol = bool(e.has_solution) if _is_pdf else has_sol
        out.append({"id": e.id, "title": e.title, "subject": e.subject, "chapter": e.chapter,
                    "class_name": getattr(e, "class_name", "") or "",
                    "test_type": e.test_type, "total_marks": e.total_marks, "duration_min": e.duration_min or (60 if e.scheduled_at else 0),
                    "medium": e.medium, "questions": nq, "teacher_name": e.teacher_name,
                    "teacher_id": e.teacher_id,
                    "scheduled_at": e.scheduled_at.isoformat() if getattr(e, "scheduled_at", None) else None,
                    "is_pdf": _is_pdf, "server_ms": _ep.ms(now),
                    "schedule_mode": "boards" if board else "competitive",
                    "late_seconds": late.get(att.id, 0) if att else 0,
                    "answers_unlock_at": (_pdf_unlock_iso(e) if _is_pdf and not board else None),
                    "status": att.status if att else "not_attempted",
                    "can_resume": resumable, "expired_resume": expired_draft,
                    "submitted": _submitted,
                    "can_view_solution": _can_sol,
                    "has_solution": _has_sol,
                    "graded": int(graded_map.get(e.id, 0)),
                    "reupload_allowed": bool(getattr(att, "reupload_allowed", False)) if att else False,
                    "reupload_remark": (getattr(att, "reupload_remark", None) or "") if att else "",
                    "awarded": att.total_awarded if att and att.status == "graded" else None})
    return out


def _pdf_unlock_iso(e):
    """Schedule set hai to (schedule + duration) — warna None (solution submit ke baad khulta hai)."""
    from datetime import timedelta
    if not getattr(e, "scheduled_at", None):
        return None
    try:
        return (e.scheduled_at + timedelta(minutes=(e.duration_min or 60))).isoformat()
    except Exception:
        return None

def _exam_access21(db, sp, ex):
    cls = _class_digits(getattr(sp, "class_level", "")) or _class_digits(sp.class_name)
    other = _class_digits(ex.class_name)
    if cls and other and cls != other:
        raise HTTPException(403, "This test is for another class.")
    if getattr(ex, 'archive_gen_id', None):
        _apply_archive_gen(db, sp, ex.archive_gen_id, ex.batch_id)
    if not db.query(Exam.id).filter(Exam.id == ex.id, Exam.is_active == True, _exam_visible_filter(db, sp)).first():
        raise HTTPException(403, "This test is not available for your batch.")
    if ex.scheduled_at and ist_now() < ex.scheduled_at:
        raise HTTPException(403, "This test opens on " + ex.scheduled_at.strftime("%d %b at %I:%M %p IST"))

def _log_exam_action(db, exam_id, student_id, action):
    """Record a student's engagement with a test (once per student per action)."""
    from models import ExamView
    try:
        _lock_exam_student(db, student_id)
        seen = db.query(ExamView).filter(ExamView.exam_id == exam_id,
                                         ExamView.student_id == student_id,
                                         ExamView.action == action).with_for_update().first()
        if not seen:
            db.add(ExamView(exam_id=exam_id, student_id=student_id, action=action))
        db.commit()
    except Exception:
        db.rollback()
        if action == "download":
            raise HTTPException(503, "Could not record this download. Retry once.")


def _student_paper_questions(db, exam_id, *, reveal=False):
    # Model diagrams can be larger than the paper itself. Fetch only authorized columns.
    fields = [ExamQuestion.q_no, ExamQuestion.question_text, ExamQuestion.question_text_hi,
              ExamQuestion.image_b64, ExamQuestion.alt_image_b64, ExamQuestion.options,
              ExamQuestion.options_hi, ExamQuestion.max_marks]
    if reveal:
        fields.extend([ExamQuestion.model_answer, ExamQuestion.model_answer_hi,
                       ExamQuestion.model_answer_image, ExamQuestion.correct_option,
                       ExamQuestion.explanation, ExamQuestion.explanation_hi])
    return (db.query(*fields).filter(ExamQuestion.exam_id == exam_id)
            .order_by(ExamQuestion.q_no, ExamQuestion.id).all())


@router.get("/exam/{exam_id}/paper")
def student_exam_paper(exam_id: int, medium: str = "english", db: Session = Depends(get_db),
                       current_user=Depends(get_student)):
    """Download the question paper PDF (counts as a download)."""
    _ensure_exam_columns(db)
    sp = get_student_profile(current_user, db)
    match = (db.query(Exam, Exam.q_pdf != "").options(defer(Exam.q_pdf), defer(Exam.s_pdf))
             .filter(Exam.id == exam_id, Exam.is_active == True).first())
    if not match:
        raise HTTPException(404, "Test not found")
    ex, uploaded = match
    _exam_access21(db, sp, ex)
    if uploaded:
        ref = ex.q_pdf
        _log_exam_action(db, exam_id, sp.id, "download")
        return __import__("r2_storage").proxy_response(ref, "application/pdf", "questions.pdf", True, sniff=True, force_proxy=True)
    qs = _student_paper_questions(db, exam_id)
    _med2 = str(medium).lower()
    if _med2.startswith("hi") or _med2.startswith("bo"):
        _kick_exam_hindi(ex.id, qs)   # non-blocking: student ki connection hold nahi hoti
    # student paper must NEVER contain answers — strip every answer field defensively
    from types import SimpleNamespace as _NS
    qs = [_NS(q_no=q.q_no, question_text=q.question_text, max_marks=q.max_marks,
              model_answer=None, options=q.options, correct_option=None, image_b64=q.image_b64,
              alt_image_b64=getattr(q, "alt_image_b64", None),
              question_text_hi=q.question_text_hi, model_answer_hi=None, options_hi=q.options_hi,
              model_answer_image=None, explanation=None, explanation_hi=None) for q in qs]
    from exam_pdf import build_exam_pdf
    data = build_exam_pdf(ex, qs, medium)
    safe = re.sub(r'[\x00-\x1f\x7f"\\/]', "-", _hsafe(ex.title or "paper")).strip()[:80] or "paper"
    _log_exam_action(db, exam_id, sp.id, "download")
    return Response(content=data, media_type="application/pdf",
                    headers={"Content-Disposition": 'attachment; filename="%s.pdf"' % safe})


@router.post("/exam/{exam_id}/track-download")
def student_exam_track_download(exam_id: int, db: Session = Depends(get_db),
                           current_user=Depends(get_student)):
    """Paper download ko track karo. Student portal ka 'Paper' button PDF ko ON-DEVICE (blob) banata
    hai -> backend ka /paper endpoint hit nahi hota tha, isliye download count hamesha 0 rehta tha.
    Ab frontend paper download hote hi ye call karta hai -> ExamView me 'download' row (ek baar per
    student) -> card ka download count aur 'Downloaded by' popup dono sahi bharte hain."""
    sp = get_student_profile(current_user, db)
    ex = (db.query(Exam).options(defer(Exam.q_pdf), defer(Exam.s_pdf))
          .filter(Exam.id == exam_id, Exam.is_active == True).first())
    if not ex:
        raise HTTPException(404, "Test not found")
    _exam_access21(db, sp, ex)
    _log_exam_action(db, exam_id, sp.id, "download")
    return {"ok": True}


@router.get("/exam/{exam_id}")
def student_get_exam(exam_id: int, db: Session = Depends(get_db), current_user=Depends(get_student)):
    _ensure_exam_columns(db)
    sp = get_student_profile(current_user, db)
    ex = db.query(Exam.id, Exam.class_name, Exam.archive_gen_id, Exam.batch_id, Exam.medium, Exam.title, Exam.subject, Exam.chapter, Exam.test_type,
                  Exam.duration_min, Exam.total_marks, Exam.teacher_name, Exam.teacher_id, Exam.scheduled_at,
                  Exam.q_count, (Exam.q_pdf != "").label("has_paper")).filter(
                  Exam.id == exam_id, Exam.is_active == True).first()
    if not ex:
        raise HTTPException(404, "Test not found")
    _exam_access21(db, sp, ex)
    att = db.query(ExamAttempt.status, ExamAttempt.reupload_allowed, ExamAttempt.reupload_remark).filter(
        ExamAttempt.exam_id == exam_id, ExamAttempt.student_id == sp.id
    ).order_by(ExamAttempt.submitted_at.desc(), ExamAttempt.id.desc()).first()
    _reup = bool(getattr(att, "reupload_allowed", False)) if att else False
    _log_exam_action(db, exam_id, sp.id, "view")
    # scheduled window: [scheduled_at, scheduled_at + duration]; stored naive = IST wall time
    now = ist_now()
    board = _ep.is_boards(db, ex)
    _exp = False
    if getattr(ex, "scheduled_at", None) is not None:
        _end_utc = ex.scheduled_at + timedelta(minutes=ex.duration_min or 60) - timedelta(hours=5, minutes=30)
        _exp = not board and now >= _ep.due(ex)
    # Solution reveal (SINGLE rule, mirrored in the card + the PDF endpoint):
    #   window over, OR (no schedule AND this student has submitted their answer sheet).
    # So a submitted student of an un-scheduled mock test can view/download the solution right
    # away; scheduled group tests still open only after the window ends.
    _submitted = bool(att and att.status in ("pending", "grading", "marking", "graded"))
    _reveal = _exp or ((board or not ex.scheduled_at) and _submitted)
    # A reload after a competitive deadline can still finish a previous
    # autosave. The player gets a zero-second session, never an extra attempt.
    closed_draft = bool(_exp and ex.test_type == "mcq" and not att and
                        _exam_drafts(db, sp.id, [ex], {}, now))
    _reveal = _reveal and not closed_draft and not _reup
    qs = _student_paper_questions(db, exam_id, reveal=_reveal)
    if (ex.medium or "").lower().startswith(("hi", "bi", "bo")):
        _kick_exam_hindi(ex.id, qs)
    questions = []
    for q in qs:
        d = {"q_no": q.q_no, "question_text": q.question_text, "max_marks": q.max_marks,
             "question_text_hi": q.question_text_hi,
             "options": q.options if ex.test_type == "mcq" else None,
             "options_hi": q.options_hi if ex.test_type == "mcq" else None,
             "image_b64": q.image_b64,
             "alt_image_b64": getattr(q, "alt_image_b64", None)}
        if _reveal:   # no keys in the player
            d.update({"model_answer": q.model_answer, "model_answer_hi": q.model_answer_hi,
                      "correct_option": q.correct_option, "explanation": q.explanation,
                      "explanation_hi": q.explanation_hi, "model_answer_image": q.model_answer_image})
        questions.append(d)
    return {"id": ex.id, "title": ex.title, "subject": ex.subject, "chapter": ex.chapter, "class_name": ex.class_name or "",
            "test_type": ex.test_type, "medium": ex.medium, "duration_min": ex.duration_min or (60 if ex.scheduled_at else 0), "total_marks": ex.total_marks,
            "teacher_name": ex.teacher_name, "teacher_id": ex.teacher_id, "questions": questions,
            "scheduled_at": ex.scheduled_at.isoformat() if getattr(ex, "scheduled_at", None) else None,
            "has_qpdf": bool(ex.has_paper), "server_ms": _ep.ms(now),
            "schedule_mode": "boards" if board else "competitive",
            "q_count": int(getattr(ex, "q_count", 0) or 0),
            "answers_unlock_at": (_pdf_unlock_iso(ex) if ex.has_paper and not board else None),
            "expired": (_exp and not _reup and not closed_draft),
            "expired_resume": closed_draft,
            "submitted": _submitted,
            "can_view_solution": _reveal,
            "reupload_allowed": _reup,
            "reupload_remark": (getattr(att, "reupload_remark", None) if att else None),
            "already_submitted": _submitted and not _reup}

def _lock_exam_student(db, student_id):
    """Serialize start, save and submit even before the first session exists.
    Use current locking reads after this lock under MySQL REPEATABLE READ."""
    if db.get_bind().dialect.name == "sqlite":
        db.query(StudentProfile).filter(StudentProfile.id == student_id).update(
            {StudentProfile.id: StudentProfile.id}, synchronize_session=False)
    else:
        db.query(StudentProfile.id).filter(StudentProfile.id == student_id).with_for_update().one()


def _exam_session(db, exam_id, student_id):
    return (db.query(ExamSession)
            .filter(ExamSession.exam_id == exam_id, ExamSession.student_id == student_id)
            .order_by(ExamSession.id.desc()).populate_existing().with_for_update().first())


def _exam_key(sess, offset=0):
    # Keep the wire format used by existing tabs and their local drafts.
    start = sess.started_at - timedelta(seconds=offset)
    return str(sess.id) + "-" + start.isoformat(timespec="seconds")


def _legacy_exam_keys(sess, previous):
    """An older client may hold the pre-flush second, one behind DATETIME(0).
    Require the same session ID, no previous attempt, and independent creation
    time consistent with rounding up (DB clocks in UTC or IST). No +/- window.
    New sessions store matching whole-second IST start and UTC creation times."""
    if previous is not None or not sess.created_at or sess.started_at.microsecond:
        return []
    skew = sess.started_at - sess.created_at
    if skew in (timedelta(seconds=1), timedelta(hours=5, minutes=30, seconds=1)):
        return [_exam_key(sess, 1)]
    return []


def _check_exam_key(sess, previous, payload):
    key = payload.get("session_key")
    if key != _exam_key(sess) and key not in _legacy_exam_keys(sess, previous):
        raise HTTPException(409, "This attempt has changed. Reopen the test to continue.",
                            headers={"X-Exam-Conflict": "session"})


@router.post("/exam/{exam_id}/start")
def student_exam_start(exam_id: int, db: Session = Depends(get_db), current_user=Depends(get_student)):
    """Server-authoritative START (Phase 6). Non-scheduled test ka timer server se chalta hai —
    reload/incognito/dusre device pe reset nahi hota. Scheduled test ka deadline global window end
    (scheduled_at + duration). Resume par wahi bacha hua time + saved answers."""
    _ensure_exam_columns(db)
    sp = get_student_profile(current_user, db)
    ex = db.query(Exam).options(defer(Exam.q_pdf), defer(Exam.s_pdf)).filter(Exam.id == exam_id, Exam.is_active == True).first()
    if not ex:
        raise HTTPException(404, "Test not found")
    _exam_access21(db, sp, ex)
    _lock_exam_student(db, sp.id)
    # A teacher-requested subjective re-upload is in grading state, even
    # after its original scheduled window closed. Respect that approval too.
    previous = db.query(ExamAttempt.status, ExamAttempt.reupload_allowed).filter(
        ExamAttempt.exam_id == exam_id, ExamAttempt.student_id == sp.id
    ).order_by(ExamAttempt.submitted_at.desc(), ExamAttempt.id.desc()).with_for_update().first()
    retake = bool(previous and previous.reupload_allowed)
    if previous and previous.status in ("graded", "grading", "marking", "pending") and not retake:
        return {"already_submitted": True}
    now = ist_now()
    board = _ep.is_boards(db, ex)
    sched = None if retake and not board else ex.scheduled_at
    if sched and now < sched:
        raise HTTPException(403, "The test has not started yet.")
    dur = int(ex.duration_min or (60 if sched else 0))
    # MySQL DATETIME can round a fractional value up to the next second.
    # Use whole seconds on write and issue the key from the persisted row.
    start = now.replace(microsecond=0)
    deadline = (sched or start) + timedelta(minutes=dur) if dur else None
    if board:
        deadline = None
    sess = _exam_session(db, exam_id, sp.id)
    saved = {}
    if sess and not sess.submitted and sess.answers and ex.test_type == "mcq":
        options = db.query(ExamQuestion.q_no, ExamQuestion.options).filter(
            ExamQuestion.exam_id == exam_id).all()
        saved = _valid_mcq_answers(options, sess.answers)
    if sched and deadline and now >= deadline and not saved:
        raise HTTPException(403, "Test window is over")
    if not sess or sess.submitted or (
            not sched and sess.expires_at and now >= sess.expires_at and not saved):
        # Rotate the row ID even for a retake granted within the same second.
        # An older tab cannot write its draft into a new attempt.
        next_id = None
        if sess:
            if db.get_bind().dialect.name == "sqlite":
                # SQLite can immediately reuse a deleted high rowid. The write
                # lock in _lock_exam_student serializes allocation here.
                from sqlalchemy import func
                next_id = db.query(func.max(ExamSession.id)).scalar() + 1
            # Some deployments have a unique (exam_id, student_id) index.
            # Flush deletion first, still within the same locked transaction.
            db.delete(sess)
            db.flush()
        sess = ExamSession(id=next_id, exam_id=exam_id, student_id=sp.id, submitted=False, answers={},
                           duration_min=dur, started_at=start, expires_at=deadline,
                           created_at=start - timedelta(hours=5, minutes=30))
        db.add(sess)
        db.flush()
        db.refresh(sess, attribute_names=["started_at", "created_at", "expires_at"], with_for_update=True)
    elif sched:
        sess.expires_at = deadline
    session_key = _exam_key(sess)
    legacy_keys = _legacy_exam_keys(sess, previous)
    owner = str(sp.id)
    due_seconds = (_ep.due(ex) - now).total_seconds() if board else None
    exp = sess.expires_at
    secs_left = (max(0, (exp - now).total_seconds()) if exp is not None else None)
    db.commit()
    return {"already_submitted": False, "scheduled": (sched is not None),
            "draft_owner": owner, "legacy_session_keys": legacy_keys,
            "session_key": session_key, "schedule_mode": "boards" if board else "competitive",
            "due_seconds": due_seconds,
            "expired_resume": secs_left == 0,
            "server_now": now.isoformat(),
            "expires_at": (exp.isoformat() if exp else None),
            "seconds_left": secs_left, "duration_min": dur,
            "saved_answers": saved}


@router.post("/exam/{exam_id}/save")
def student_exam_save(exam_id: int, payload: dict = Body(...), db: Session = Depends(get_db),
                      current_user=Depends(get_student)):
    """Autosave MCQ answers + heartbeat (Phase 6). Refresh par answers wapas; server se bacha hua
    time + expired flag. Ek hi writer (student) -> last-write-wins safe."""
    sp = get_student_profile(current_user, db)
    _lock_exam_student(db, sp.id)
    sess = _exam_session(db, exam_id, sp.id)
    now = ist_now()
    if not sess or sess.submitted:
        return {"ok": False, "server_now": now.isoformat()}
    ex = db.query(Exam.id, Exam.scheduled_at, Exam.duration_min).filter(Exam.id == exam_id, Exam.is_active == True).first()
    if not ex or (ex.scheduled_at and now < ex.scheduled_at):
        raise HTTPException(403, "Test unavailable.")
    previous = None
    if ex.scheduled_at or payload.get("session_key") != _exam_key(sess):
        previous = db.query(ExamAttempt.status, ExamAttempt.reupload_allowed).filter(
            ExamAttempt.exam_id == exam_id, ExamAttempt.student_id == sp.id
        ).order_by(ExamAttempt.submitted_at.desc(), ExamAttempt.id.desc()).with_for_update().first()
    _check_exam_key(sess, previous, payload)
    board = _ep.is_boards(db, ex)
    exp = None if board else sess.expires_at
    if not board and ex.scheduled_at and not (previous and previous.reupload_allowed):
        # A teacher-approved retake has its own new deadline, even if it
        # started before the original competitive window closed.
        exp = min(exp, _ep.due(ex)) if exp else _ep.due(ex)
    ans = payload.get("mcq_answers")
    if isinstance(ans, dict) and (not exp or now < exp):
        sess.answers = ans
        sess.updated_at = now
        db.commit()
    secs_left = (max(0, (exp - now).total_seconds()) if exp is not None else None)
    expired = (exp is not None and now >= exp)
    return {"ok": True, "server_now": now.isoformat(),
            "seconds_left": secs_left, "expired": bool(expired)}


@router.post("/exam/{exam_id}/submit")
def student_submit_exam(exam_id: int, payload: dict = Body(...), background_tasks: BackgroundTasks = None, db: Session = Depends(get_db), current_user=Depends(get_student)):
    _ensure_exam_columns(db)
    sp = get_student_profile(current_user, db)
    ex = db.query(Exam).options(defer(Exam.q_pdf), defer(Exam.s_pdf)).filter(Exam.id == exam_id, Exam.is_active == True).first()
    if not ex:
        raise HTTPException(404, "Test not found")
    _exam_access21(db, sp, ex)
    objective = ex.test_type == "mcq"
    _lock_exam_student(db, sp.id)
    previous = db.query(ExamAttempt).options(defer(ExamAttempt.answer_image_b64)).filter(
        ExamAttempt.exam_id == exam_id, ExamAttempt.student_id == sp.id
    ).order_by(ExamAttempt.submitted_at.desc(), ExamAttempt.id.desc()).with_for_update().all()
    _prev = previous[0] if previous else None
    _reup = bool(_prev and _prev.reupload_allowed)
    _prev_remark = _prev.reupload_remark if _prev else None
    # A lost response must not let a retry replace a submitted handwritten
    # sheet, send duplicate notifications or award a second set of points.
    if _prev and not _reup and _prev.status in ("grading", "marking", "graded", "pending"):
        return {"status": "graded" if _prev.status == "graded" else "grading",
                "already_submitted": True}
    if not _reup and any(row.status == "graded" for row in previous):
        if objective:
            # A retry after a lost HTTP response acknowledges the committed attempt.
            return {"status": "graded", "already_submitted": True}
        raise HTTPException(400, "You have already submitted this test")
    _sess = _exam_session(db, exam_id, sp.id)
    now = ist_now()
    board = _ep.is_boards(db, ex)
    from_snapshot = False
    if objective:
        if not _sess or _sess.submitted:
            raise HTTPException(409, "Open the test before submitting.")
        _check_exam_key(_sess, _prev, payload)
        if not isinstance(payload.get("mcq_answers"), dict):
            raise HTTPException(400, "Missing test answers.")
        if not board and ((_sess.expires_at and now >= _sess.expires_at) or
                (not _reup and ex.scheduled_at and now >= _ep.due(ex))):
            from_snapshot = True
    if ex.scheduled_at is not None and not _reup:
        if now < ex.scheduled_at:
            raise HTTPException(403, "The test has not started yet.")
        if not board and now >= _ep.due(ex):
            # Only finalize a session that had already reached the scheduled
            # deadline. No client answer or attempt metadata can change the score.
            if not (objective and from_snapshot and payload.get("finalize_saved") is True):
                raise HTTPException(403, "Test window is over — submission closed")
    if objective:
        qs = db.query(ExamQuestion.q_no, ExamQuestion.max_marks, ExamQuestion.options, ExamQuestion.correct_option).filter(
            ExamQuestion.exam_id == exam_id).order_by(ExamQuestion.q_no).all()
        answers = _valid_mcq_answers(qs, _sess.answers if from_snapshot else payload["mcq_answers"])
        answered = [q.q_no for q in qs if str(q.q_no) in answers]
        if not answered:
            raise HTTPException(409, "No answers were saved before time ran out. No score recorded." if from_snapshot
                                else "Answer at least one question. No score recorded.")
        answered_set = set(answered)
        payload = dict(payload, mcq_answers=answers, attempted=answered,
                       skipped=[q.q_no for q in qs if q.q_no not in answered_set])
        _sess.answers = answers
    elif board:
        # Only accept an actual uploaded file on the Boards route. Do this before
        # changing an existing attempt, awarding points or unlocking the key.
        import base64, binascii
        upload = payload.get("answer_image_b64")
        if not isinstance(upload, str) or not upload:
            raise HTTPException(400, "Upload your answer sheet as a photo or PDF.")
        try:
            data = upload.partition(",")[2] if upload.startswith("data:") else upload
            raw = base64.b64decode(data, validate=True)
        except (ValueError, binascii.Error):
            raise HTTPException(422, "Your answer sheet could not be read. Select the file again.")
        is_image = (raw.startswith((b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n", b"GIF87a", b"GIF89a", b"BM", b"II*\x00", b"MM\x00*"))
                    or (raw[:4] == b"RIFF" and raw[8:12] == b"WEBP")
                    or (raw[4:8] == b"ftyp" and raw[8:12] in (b"heic", b"heif", b"avif", b"mif1", b"heix")))
        is_pdf = b"%PDF-" in raw[:1024] and b"%%EOF" in raw[-4096:]
        if not (is_pdf or is_image) or len(raw) < 32:
            raise HTTPException(422, "Choose a complete PDF or a clear photo of your answers.")
        del raw, data
    if previous:
        ids = [row.id for row in previous]
        db.query(_ep.SubmissionTiming).filter(_ep.SubmissionTiming.attempt_id.in_(ids)).delete(synchronize_session=False)
        db.query(ExamResult).filter(ExamResult.attempt_id.in_(ids)).delete(synchronize_session=False)
        for old in previous:
            db.delete(old)
        db.flush()
    att = ExamAttempt(exam_id=exam_id, student_id=sp.id, student_name=current_user.name, status="grading",
                      reupload_allowed=False, reupload_remark=_prev_remark,
                      attempted=(payload.get("attempted") if isinstance(payload.get("attempted"), list) else None),
                      skipped=(payload.get("skipped") if isinstance(payload.get("skipped"), list) else None))
    try:
        _vl = (payload.get("lang") or "").strip().lower()[:8]
        att.view_lang = _vl if _vl in ("en", "hi", "hg") else None
    except Exception:
        att.view_lang = None
    _progress_key = sp.id
    db.add(att); db.flush()
    late_seconds = _ep.record(db, ex, att, now, board)
    if _sess and not _sess.submitted:
        _sess.submitted = True
        _sess.updated_at = now
    if not _reup:   # re-upload par dobara XP nahi (farming se bachao)
        try:
            _award_xp(db, sp.id, _XP_TEST, "test", "Attempted test: %s" % (ex.title or ex.subject or ""))
        except Exception:
            pass
    teacher = ex.teacher_name or "your teacher"
    if ex.test_type == "mcq":
        att.mcq_answers = payload.get("mcq_answers") or {}
        results, total = grading.grade_mcq(qs, att.mcq_answers)
        _exam_save_results(db, att, results)
        att.total_awarded = total; att.status = "graded"; att.graded_at = datetime.utcnow()
        att.verdict = _exam_verdict(total, ex.total_marks)
        att.overall_feedback = _exam_verdict_line(att.verdict, teacher)
        _notify_exam_result(db, att, ex)
        db.commit()
        _expire_exam_progress(_progress_key)
        return {"status": "graded", "late_seconds": late_seconds, "message": _exam_thankyou(teacher), "teacher_name": teacher,
                "saved_snapshot": from_snapshot, "attempted": payload["attempted"], "skipped": payload["skipped"]}
    # subjective: store the sheet - the TEACHER checks it manually from their portal
    # (AI auto-checking is disabled to keep the system free of API costs)
    img = payload.get("answer_image_b64") or ""
    if not img:
        raise HTTPException(400, "Please upload your handwritten answer sheet")
    # Real mime from the data-URI header (PDF ya image) — normalize() khud bhi magic-bytes
    # se sniff karta hai, par sahi hint dena belt-and-suspenders hai. "image/jpeg" hard-code
    # karna hi corruption ki jad thi (PDF -> image/jpeg -> browser me "corrupt").
    _hint = "application/octet-stream"
    try:
        if isinstance(img, str) and img.startswith("data:") and "," in img:
            _hint = img.split(",", 1)[0].split(":", 1)[1].split(";", 1)[0] or _hint
    except Exception:
        _hint = "application/octet-stream"
    att.answer_image_b64 = __import__("r2_storage").normalize(img, "exam-answers", _hint)
    att.status = "grading"   # shown to the student as "with teacher for checking"
    # reupload_remark record ke liye bana rehta hai (teacher portal + student note); dobara
    # upload ka banner reupload_allowed=False hone se apne aap hat jata hai.
    db.commit()
    _expire_exam_progress(_progress_key)
    if background_tasks is not None:
        try:
            background_tasks.add_task(_notify_submission, ex.teacher_id, ex.subject, (ex.title or ex.subject), current_user.name)
        except Exception:
            pass
    return {"status": "grading", "late_seconds": late_seconds, "message": _exam_thankyou(teacher), "teacher_name": teacher,
            "note": "Your answer sheet has been received. %s will check it and your marks will appear here with a notification." % teacher}

@router.get("/exam/{exam_id}/result")
def student_exam_result(exam_id: int, db: Session = Depends(get_db), current_user=Depends(get_student)):
    from sqlalchemy import func
    _ensure_exam_columns(db)
    sp = get_student_profile(current_user, db)
    ex = db.query(Exam.id, Exam.q_count, Exam.scheduled_at, Exam.duration_min, Exam.test_type, Exam.total_marks, Exam.title, Exam.teacher_name, Exam.subject, Exam.medium, Exam.class_name, Exam.archive_gen_id, Exam.batch_id, func.length(Exam.q_pdf).label("has_paper"), func.length(Exam.s_pdf).label("has_key")).filter(Exam.id == exam_id).first()
    if not ex:
        raise HTTPException(404, "Test not found")
    _exam_access21(db, sp, ex)
    attempt = db.query(ExamAttempt, (ExamAttempt.answer_image_b64 != "").label("has_answer")).options(
        defer(ExamAttempt.answer_image_b64)).filter(ExamAttempt.exam_id == exam_id, ExamAttempt.student_id == sp.id).order_by(ExamAttempt.submitted_at.desc()).first()
    if not attempt:
        raise HTTPException(404, "No attempt found")
    att, has_answer = attempt
    if att.status not in ("grading", "marking", "graded", "pending"):
        raise HTTPException(404, "No submission found.")
    qmap = {q.q_no: q for q in db.query(ExamQuestion).options(
        defer(ExamQuestion.image_b64), defer(ExamQuestion.alt_image_b64), defer(ExamQuestion.model_answer_image)
    ).filter(ExamQuestion.exam_id == exam_id).all()}
    res = db.query(ExamResult).filter(ExamResult.attempt_id == att.id).order_by(ExamResult.q_no).all()
    sel_map = att.mcq_answers or {}
    items = []
    for r in res:
        qq = None if ex.has_paper and ex.test_type != "mcq" else qmap.get(r.q_no)
        it = {"q_no": r.q_no, "question": (qq.question_text if qq else ""),
              "question_hi": (qq.question_text_hi if qq else None),
              "marks": r.marks_awarded, "max": r.max_marks, "remark": r.remark}
        if ex.test_type == "mcq" and qq:
            your = sel_map.get(str(r.q_no), sel_map.get(r.q_no))
            it.update({
                "options": qq.options or [], "options_hi": qq.options_hi,
                "your_answer": your, "correct_answer": qq.correct_option,
                "is_correct": bool(r.max_marks) and (r.marks_awarded or 0) >= r.max_marks,
                "explanation": qq.explanation, "explanation_hi": qq.explanation_hi,
            })
        items.append(it)
    board = _ep.is_boards(db, ex)
    # The result is a fallback for the solution viewer. Keep the receipt,
    # but never return prior answer keys during an approved retake.
    can_view = not att.reupload_allowed and (
        board or not ex.scheduled_at or ist_now() >= _ep.due(ex))
    if not can_view:
        items = []
    return {"schedule_mode": "boards" if board else "competitive",
            "can_view_solution": can_view, "is_pdf": bool(ex.has_paper),
            "q_count": (ex.q_count or 0) if ex.has_paper else len(qmap),
            "solution_at_ms": _ep.ms(_ep.due(ex)) if not can_view and not att.reupload_allowed else None,
            "has_solution": bool(ex.has_key) if ex.has_paper else any(q.model_answer or q.correct_option or q.explanation for q in qmap.values()),
            "late_seconds": _ep.late_map(db, [att.id]).get(att.id, 0), "status": att.status, "title": ex.title, "teacher_name": ex.teacher_name,
            "subject": ex.subject, "duration_min": ex.duration_min or (60 if ex.scheduled_at else 0),
            "total_awarded": att.total_awarded if att.status == "graded" else None, "total_marks": ex.total_marks,
            "verdict": att.verdict, "feedback": att.overall_feedback,
            "test_type": ex.test_type, "medium": ex.medium, "results": items,
            "view_lang": getattr(att, "view_lang", None),
            "has_answer": bool(has_answer),
            "reupload_allowed": bool(getattr(att, "reupload_allowed", False)),
            "reupload_remark": (getattr(att, "reupload_remark", None) or "")}


@router.get("/exam/{exam_id}/answer")
def student_answer_sheet(exam_id: int, db: Session = Depends(get_db), current_user=Depends(get_student)):
    """Download the student's own uploaded handwritten answer sheet."""
    _ensure_exam_columns(db)
    sp = get_student_profile(current_user, db)
    att = db.query(ExamAttempt.id, ExamAttempt.answer_image_b64, ExamAttempt.status,
                   ExamAttempt.total_awarded, ExamAttempt.verdict).filter(
        ExamAttempt.exam_id == exam_id, ExamAttempt.student_id == sp.id
    ).order_by(ExamAttempt.submitted_at.desc(), ExamAttempt.id.desc()).first()
    if not att or not att.answer_image_b64:
        raise HTTPException(404, "No answer sheet found")
    import r2_storage as storage
    if str(att.answer_image_b64).startswith("http"):
        # Same authenticated origin as the other viewers, even when storage lacks CORS headers.
        return storage.proxy_response(att.answer_image_b64, "image/jpeg", "my-answer", False, sniff=True, force_proxy=True)
    # Older DB records can be bare base64 or have an inaccurate data URL MIME type.
    try:
        raw = "".join(att.answer_image_b64.split(",")[-1].split())
        data = base64.b64decode(raw + "=" * (-len(raw) % 4))
    except Exception:
        raise HTTPException(400, "Could not read the answer sheet")
    mime = storage._sniff_ct(data)
    if not mime or not (mime.startswith("image/") or mime == "application/pdf"):
        raise HTTPException(400, "Could not read the answer sheet")
    # once checked, stamp the awarded marks on the sheet itself (photo or PDF)
    if (att.status or "") == "graded":
        ex = db.query(Exam.total_marks).filter(Exam.id == exam_id).first()
        if ex:
            res = db.query(ExamResult).filter(
                ExamResult.attempt_id == att.id).order_by(ExamResult.q_no).all()
            per_q = [{"q_no": r.q_no, "marks": r.marks_awarded, "max": r.max_marks}
                     for r in res]
            from exam_pdf import stamp_marks_on_answer
            data, mime = stamp_marks_on_answer(
                data, mime, att.total_awarded or 0, ex.total_marks, att.verdict,
                per_q=per_q)
    return Response(content=data, media_type=mime)


# ============================================================
#  SMART LECTURE VERIFICATION — STUDENT SIDE + GAMIFICATION
# ============================================================
from models import (Lecture, LectureQuestion, LectureVerification,
                    StudentStats, ActivityLog)

_XP_LECTURE = 20
_XP_DPP = 15
_XP_TEST = 25
_MAX_ATTEMPTS = 3          # wrong tries before a cooldown kicks in
_COOLDOWN_MIN = 10         # minutes to wait after exhausting attempts

_BADGES = [
    ("first_verify", "First Step", "Verify your first lecture"),
    ("five_verify", "Getting Serious", "Verify 5 lectures"),
    ("week_streak", "On Fire", "7-day study streak"),
    ("dpp_10", "DPP Machine", "Submit 10 DPPs"),
    ("test_5", "Test Ace", "Attempt 5 tests"),
    ("xp_500", "Rising Star", "Earn 500 XP"),
]


def _get_stats(db, student_id):
    st = db.query(StudentStats).filter(StudentStats.student_id == student_id).first()
    if st:
        return st
    # race-safe create: do request ek saath aayein to duplicate na ho.
    # savepoint me try -> IntegrityError (doosri request ne bana diya) -> re-query.
    from sqlalchemy.exc import IntegrityError
    try:
        sp = db.begin_nested()
        try:
            st = StudentStats(student_id=student_id, xp=0, streak=0, best_streak=0, badges=[])
            db.add(st)
            db.flush()
            sp.commit()
            return st
        except IntegrityError:
            sp.rollback()
            st = db.query(StudentStats).filter(StudentStats.student_id == student_id).first()
        except Exception:
            try:
                sp.rollback()
            except Exception:
                pass
            st = db.query(StudentStats).filter(StudentStats.student_id == student_id).first()
    except Exception:
        st = None
    if st is None:
        # LAST RESORT: transient in-memory stats — endpoint crash na ho (RAM/log flood fix)
        st = StudentStats(student_id=student_id, xp=0, streak=0, best_streak=0, badges=[])
    return st


def _touch_streak(st):
    """Update the consecutive-day streak based on today vs last active day."""
    today = ist_today()
    if st.last_active_day == today:
        return
    if st.last_active_day == today - timedelta(days=1):
        st.streak = (st.streak or 0) + 1
    else:
        st.streak = 1
    st.best_streak = max(st.best_streak or 0, st.streak)
    st.last_active_day = today


def _award_xp(db, student_id, amount, kind, text):
    st = _get_stats(db, student_id)
    st.xp = (st.xp or 0) + amount
    _touch_streak(st)
    db.add(ActivityLog(student_id=student_id, kind=kind, text=text, xp=amount, day=ist_today()))
    _recompute_badges(db, student_id, st)


def _recompute_badges(db, student_id, st):
    have = set(st.badges or [])
    vcount = db.query(LectureVerification).filter(
        LectureVerification.student_id == student_id, LectureVerification.status == "verified").count()
    from models import Material
    dpp_count = db.query(Material).options(defer(Material.content_b64)).filter(Material.student_id == student_id,
                                          Material.material_type == "answer").count()
    test_count = db.query(ExamAttempt).filter(ExamAttempt.student_id == student_id).count()
    checks = {
        "first_verify": vcount >= 1, "five_verify": vcount >= 5,
        "week_streak": (st.streak or 0) >= 7, "dpp_10": dpp_count >= 10,
        "test_5": test_count >= 5, "xp_500": (st.xp or 0) >= 500,
    }
    for k, ok in checks.items():
        if ok:
            have.add(k)
    st.badges = list(have)


def _check_answer(q, ans):
    """Grade a verification answer. Returns True/False. Never trusts the client
    for correctness - correctness is computed here from the stored answer."""
    ans = ("" if ans is None else str(ans)).strip()
    correct = (q.correct or "").strip()
    if not ans:
        return False
    t = q.qtype
    if t == "true_false":
        return ans.lower() in (correct.lower(), correct.lower()[:1])
    if t == "numerical":
        try:
            got = float(ans); exp = float(correct)
            tol = q.tolerance if q.tolerance is not None else 0.001
            return abs(got - exp) <= tol
        except Exception:
            return ans.lower() == correct.lower()
    if t in ("mcq", "image_mcq"):
        # accept exact option text OR option index (0/1/2/3) OR letter (A/B/C/D)
        if ans.lower() == correct.lower():
            return True
        opts = q.options or []
        idx = None
        if ans.isdigit():
            idx = int(ans)
        elif len(ans) == 1 and ans.upper() in "ABCD":
            idx = "ABCD".index(ans.upper())
        if idx is not None and 0 <= idx < len(opts):
            return (opts[idx] or "").strip().lower() == correct.lower()
        return False
    # fill_blank: case-insensitive, allow comma-separated acceptable answers
    accepts = [a.strip().lower() for a in re.split(r"[|,/]", correct) if a.strip()]
    return ans.lower() in accepts if accepts else (ans.lower() == correct.lower())


def _lecture_public(q, include_correct=False):
    """Serialize a question for the student popup - correct answer NEVER sent."""
    d = {"id": q.id, "qtype": q.qtype, "question": q.question, "question_hi": q.question_hi,
         "has_image": bool(q.image_b64), "options": q.options or [],
         "options_hi": q.options_hi or [],
         "option_images_count": len(q.option_images or [])}
    return d


def _lecture_scope(db, sp, *, batch=None, direct=False):
    # Files may be opened from a timetable for another enrolled batch.
    # Lists and progress always use the selected course.
    ids = _enrolled_batches_ordered(db, sp) if direct else _student_batch_ids(db, sp, batch)
    grade = _class_digits(sp.class_level) or _class_digits(sp.class_name)
    return _audience.visible_to(ids, grade)


def _accessible_lecture(db, sp, lecture_id):
    lec = (db.query(Lecture).options(defer(Lecture.pdf_b64), defer(Lecture.dpp_b64))
           .filter(Lecture.id == lecture_id, Lecture.is_active.is_(True),
                   _lecture_scope(db, sp, direct=True)).first())
    if not lec:
        raise HTTPException(404, "Lecture not found")
    if _subj_norm(lec.subject) not in {_subj_norm(x) for x in (sp.subjects or [])}:
        raise HTTPException(403, "Not your subject")
    return lec


@router.get("/lectures")
def student_lectures(db: Session = Depends(get_db), current_user=Depends(get_student)):
    """Lectures for the student's subjects with their verification state."""
    sp = get_student_profile(current_user, db)
    subs = sp.subjects or []
    lecs = db.query(Lecture.id, Lecture.title, Lecture.subject, Lecture.chapter, Lecture.part,
                    Lecture.teacher_name, Lecture.lecture_date, Lecture.created_at, Lecture.summary,
                    Lecture.homework,
                    (Lecture.pdf_b64.isnot(None) & (Lecture.pdf_b64 != "")).label("has_pdf"),
                    (Lecture.dpp_b64.isnot(None) & (Lecture.dpp_b64 != "")).label("has_dpp")).filter(
        Lecture.is_active == True, Lecture.subject.in_(subs), _lecture_scope(db, sp)).order_by(
        Lecture.created_at.desc()).all() if subs else []
    verified = {}
    if lecs:
        for v in db.query(LectureVerification).filter(
                LectureVerification.student_id == sp.id,
                LectureVerification.lecture_id.in_([l.id for l in lecs])).order_by(LectureVerification.id):
            verified.setdefault(v.lecture_id, v)
    out = []
    for l in lecs:
        v = verified.get(l.id)
        cooling = bool(v and v.cooldown_until and v.cooldown_until > datetime.utcnow())
        out.append({
            "id": l.id, "title": l.title, "subject": l.subject, "chapter": l.chapter,
            "part": l.part, "teacher_name": l.teacher_name,
            "date": str(l.lecture_date) if l.lecture_date else str(l.created_at)[:10],
            "summary": l.summary, "homework": l.homework,
            "has_pdf": bool(l.has_pdf), "has_dpp": bool(l.has_dpp),
            "status": (v.status if v else "pending"),
            "attempts": (v.attempts if v else 0),
            "cooling": cooling,
            "cooldown_until": (v.cooldown_until.isoformat() if cooling else None),
        })
    return out


@router.get("/lecture/{lecture_id}/question")
def get_verification_question(lecture_id: int, db: Session = Depends(get_db),
                              current_user=Depends(get_student)):
    """Return a RANDOM verification question (without the answer) for the popup."""
    import random
    sp = get_student_profile(current_user, db)
    lec = _accessible_lecture(db, sp, lecture_id)
    v = db.query(LectureVerification).filter(
        LectureVerification.lecture_id == lecture_id, LectureVerification.student_id == sp.id).first()
    if v and v.status == "verified":
        raise HTTPException(400, "Already verified")
    if v and v.cooldown_until and v.cooldown_until > datetime.utcnow():
        wait = int((v.cooldown_until - datetime.utcnow()).total_seconds() // 60) + 1
        raise HTTPException(429, "Too many attempts. Try again in %d min." % wait)
    qs = db.query(LectureQuestion).filter(LectureQuestion.lecture_id == lecture_id).all()
    if not qs:
        raise HTTPException(400, "No verification question set for this lecture")
    q = random.choice(qs)
    return {"lecture_id": lecture_id, "question": _lecture_public(q),
            "attempts_left": _MAX_ATTEMPTS - (v.attempts if v else 0)}


@router.get("/lecture/{lecture_id}/file")
def student_lecture_file(lecture_id: int, kind: str = "pdf", db: Session = Depends(get_db),
                         current_user=Depends(get_student)):
    """Download a lecture's notes PDF or DPP PDF."""
    sp = get_student_profile(current_user, db)
    lec = _accessible_lecture(db, sp, lecture_id)
    raw = lec.dpp_b64 if kind == "dpp" else lec.pdf_b64
    fname = (lec.dpp_filename if kind == "dpp" else lec.pdf_filename) or ("%s.pdf" % kind)
    if not raw:
        raise HTTPException(404, "File not available")
    # R2-hosted file -> redirect (free egress, no server RAM). Old base64 -> serve.
    if isinstance(raw, str) and raw.startswith("http"):
        return __import__("r2_storage").file_response(raw, "application/pdf", fname, True)
    try:
        data = base64.b64decode(raw.split(",")[-1])
    except Exception:
        raise HTTPException(400, "Bad file")
    return Response(content=data, media_type="application/pdf",
                    headers={"Content-Disposition": 'attachment; filename="%s"' % fname})


@router.get("/lecture-question/{qid}/image")
def lecture_question_image(qid: int, which: int = -1, db: Session = Depends(get_db),
                           current_user=Depends(get_student)):
    q = db.query(LectureQuestion).filter(LectureQuestion.id == qid).first()
    if not q:
        raise HTTPException(404, "Not found")
    _accessible_lecture(db, get_student_profile(current_user, db), q.lecture_id)
    raw = None
    if which >= 0:
        imgs = q.option_images or []
        if which < len(imgs):
            raw = imgs[which]
    else:
        raw = q.image_b64
    if not raw:
        raise HTTPException(404, "No image")
    if str(raw).startswith("http"):
        return __import__("r2_storage").file_response(raw, "image/jpeg", None, False)
    try:
        data = base64.b64decode(raw.split(",")[-1])
    except Exception:
        raise HTTPException(400, "Bad image")
    return Response(content=data, media_type="image/jpeg")


@router.post("/lecture/{lecture_id}/verify")
def verify_lecture(lecture_id: int, payload: dict = Body(...),
                   db: Session = Depends(get_db), current_user=Depends(get_student)):
    """Grade the student's verification answer. On correct: mark verified, award
    XP, update streak/badges. On wrong: increment attempts, apply cooldown when
    exhausted. Correctness is computed server-side - the client cannot fake it."""
    sp = get_student_profile(current_user, db)
    lec = _accessible_lecture(db, sp, lecture_id)
    qid = payload.get("question_id")
    q = db.query(LectureQuestion).filter(
        LectureQuestion.id == qid, LectureQuestion.lecture_id == lecture_id).first()
    if not q:
        raise HTTPException(400, "Invalid question")

    v = db.query(LectureVerification).filter(
        LectureVerification.lecture_id == lecture_id, LectureVerification.student_id == sp.id).first()
    if not v:
        v = LectureVerification(lecture_id=lecture_id, student_id=sp.id, status="pending", attempts=0)
        db.add(v); db.flush()
    if v.status == "verified":
        return {"correct": True, "already": True, "message": "Already verified"}
    if v.cooldown_until and v.cooldown_until > datetime.utcnow():
        wait = int((v.cooldown_until - datetime.utcnow()).total_seconds() // 60) + 1
        raise HTTPException(429, "Please wait %d min before trying again." % wait)

    ok = _check_answer(q, payload.get("answer"))
    v.attempts = (v.attempts or 0) + 1
    v.last_attempt = datetime.utcnow()

    if ok:
        v.status = "verified"; v.verified_at = datetime.utcnow(); v.xp_awarded = _XP_LECTURE
        v.cooldown_until = None
        _award_xp(db, sp.id, _XP_LECTURE, "lecture", "Verified lecture: %s" % (lec.title or lec.subject))
        db.commit()
        st = _get_stats(db, sp.id)
        return {"correct": True, "message": "Lecture verified! +%d XP" % _XP_LECTURE,
                "xp": st.xp, "streak": st.streak}
    else:
        left = _MAX_ATTEMPTS - v.attempts
        if left <= 0:
            v.cooldown_until = datetime.utcnow() + timedelta(minutes=_COOLDOWN_MIN)
            v.attempts = 0
            db.commit()
            raise HTTPException(429, "Incorrect. Too many tries - wait %d min and revise the lecture." % _COOLDOWN_MIN)
        db.commit()
        return {"correct": False, "attempts_left": left,
                "message": "Incorrect answer. Revise the lecture and try again. (%d left)" % left}


@router.post("/lecture/{lecture_id}/mark-done")
def mark_lecture_done(lecture_id: int, db: Session = Depends(get_db),
                      current_user=Depends(get_student)):
    """v98: verification questions removed — the student directly marks the
    lecture done. Idempotent: the lecture XP is awarded exactly once."""
    sp = get_student_profile(current_user, db)
    lec = _accessible_lecture(db, sp, lecture_id)
    v = db.query(LectureVerification).filter(
        LectureVerification.lecture_id == lecture_id, LectureVerification.student_id == sp.id).first()
    if not v:
        v = LectureVerification(lecture_id=lecture_id, student_id=sp.id, status="pending", attempts=0)
        db.add(v); db.flush()
    if v.status == "verified":
        return {"ok": True, "already": True, "message": "Already marked done"}
    v.status = "verified"; v.verified_at = datetime.utcnow(); v.xp_awarded = _XP_LECTURE
    v.cooldown_until = None
    _award_xp(db, sp.id, _XP_LECTURE, "lecture", "Lecture marked done: %s" % (lec.title or lec.subject))
    db.commit()
    st = _get_stats(db, sp.id)
    return {"ok": True, "message": "Lecture marked done! +%d XP" % _XP_LECTURE,
            "xp": st.xp, "streak": st.streak}


# ============================================================
#  ACADEMIC PERFORMANCE DASHBOARD (analytics + leaderboard)
# ============================================================
def _student_xp_map(db):
    """Har student ki XP — SYLLABUS TRACKER based:
    syllabus me 'done' kiye chapters x 20 + DPP submit x 15 + test attempt x 25.
    (Purana lecture-verify feature hat gaya — uske points nahi milte. Ranking isi se banti hai.)"""
    import json
    from sqlalchemy import text as _t, func as _func
    from models import DppAnswer, ExamAttempt
    xp = {}
    # 1. Syllabus tracker me mark-done kiye chapters (chapter_plans.done JSON array) x 20
    try:
        for sid, done_json in db.execute(_t("SELECT student_id, done FROM chapter_plans")):
            if sid is None:
                continue
            try:
                n = len(json.loads(done_json) if done_json else [])
            except Exception:
                n = 0
            if n:
                xp[sid] = xp.get(sid, 0) + n * _XP_LECTURE
    except Exception:
        pass
    # 2. DPP submissions x 15
    try:
        for sid, c in db.query(DppAnswer.student_id, _func.count(DppAnswer.id)).filter(DppAnswer.status != "staged").group_by(DppAnswer.student_id).all():
            if sid is not None:
                xp[sid] = xp.get(sid, 0) + int(c or 0) * _XP_DPP
    except Exception:
        pass
    # 3. Test attempts x 25
    try:
        for sid, c in db.query(ExamAttempt.student_id, _func.count(ExamAttempt.id)).group_by(ExamAttempt.student_id).all():
            if sid is not None:
                xp[sid] = xp.get(sid, 0) + int(c or 0) * _XP_TEST
    except Exception:
        pass
    return xp


def _cached_xp_map(db):
    import time
    cache = globals().setdefault("_XPMAP_CACHE", {"t": 0.0, "m": {}})
    if time.time() - cache["t"] > 60:
        cache["m"] = _student_xp_map(db)
        cache["t"] = time.time()
    return cache["m"]


def _expire_exam_progress(student_id):
    for key in list(_STU_PERF_CACHE):
        if key[0] == student_id:
            _STU_PERF_CACHE.pop(key, None)
    if "_XPMAP_CACHE" in globals():
        _XPMAP_CACHE["t"] = 0.0


def _compute_ranks(db, sp):
    """Real batch + overall ranks across all students, by XP."""
    xp_map = _cached_xp_map(db)
    from sqlalchemy.orm import load_only as _lo
    all_students = db.query(StudentProfile).options(
        _lo(StudentProfile.id, StudentProfile.batch_name)).all()
    # ensure every student has an xp entry (default 0)
    scored = []
    for s in all_students:
        scored.append((s.id, xp_map.get(s.id, 0), (s.batch_name or "")))
    # overall
    ordered = sorted(scored, key=lambda x: x[1], reverse=True)
    overall_rank = next((i + 1 for i, (sid, _, _) in enumerate(ordered) if sid == sp.id), None)
    total = len(ordered) or 1
    # batch
    my_batch = sp.batch_name or ""
    batch_list = sorted([x for x in scored if x[2] == my_batch], key=lambda x: x[1], reverse=True)
    batch_rank = next((i + 1 for i, (sid, _, _) in enumerate(batch_list) if sid == sp.id), None)
    top_pct = round((overall_rank / total) * 100) if overall_rank else 100
    return {"overall_rank": overall_rank, "overall_total": total,
            "batch_rank": batch_rank, "batch_total": len(batch_list) or 1,
            "top_percent": top_pct}





def _exam_ranking_locked(exam):
    """RANKING student ko dikhe ya nahi (marks hamesha dikhte hain — ye sirf ranking gate).
    auto -> dikhe (pehle jaisa). manual -> declare hone par hi. off -> kabhi nahi.
    Returns (locked: bool, mode: str)."""
    mode = (getattr(exam, "ranking_mode", "") or "auto").lower()
    if mode == "off":
        return True, "off"
    if mode == "manual":
        return (not bool(getattr(exam, "ranking_declared", False))), "manual"
    return False, "auto"

@router.get("/exam/{exam_id}/pdf")
def student_exam_pdf(exam_id: int, kind: str = "q", db: Session = Depends(get_db), current_user=Depends(get_student)):
    """Mission 75 PDF test: question paper hamesha; answer paper sirf time khatam hone par."""
    from models import Exam
    from datetime import datetime, timedelta
    sp = get_student_profile(current_user, db)
    if kind not in ("q", "a"):
        raise HTTPException(400, "Choose questions or answers.")
    ex = (db.query(Exam).options(defer(Exam.q_pdf), defer(Exam.s_pdf))
          .filter(Exam.id == exam_id, Exam.is_active == True, Exam.q_pdf != "").first())
    if not ex:
        raise HTTPException(status_code=404, detail="Not found")
    _exam_access21(db, sp, ex)
    if kind == "a":
        att = db.query(ExamAttempt.status, ExamAttempt.reupload_allowed).filter(
            ExamAttempt.exam_id == exam_id, ExamAttempt.student_id == sp.id
        ).order_by(ExamAttempt.submitted_at.desc(), ExamAttempt.id.desc()).first()
        if att and att.reupload_allowed:
            raise HTTPException(403, "Answers unlock after you submit the new attempt.")
        if ex.scheduled_at and not _ep.is_boards(db, ex):
            unlock = ex.scheduled_at + timedelta(minutes=(ex.duration_min or 60))
            if ist_now() < unlock:
                raise HTTPException(status_code=403, detail="Answers unlock at " + unlock.strftime("%d %b, %I:%M %p"))
            if not att and _exam_drafts(db, sp.id, [ex], {}, ist_now()):
                raise HTTPException(403, "Submit your saved answers to unlock the solution.")
        else:
            if not (att and att.status in ("pending", "grading", "marking", "graded")):
                raise HTTPException(status_code=403, detail="Answers unlock after you submit the test.")
        if not ex.s_pdf:
            raise HTTPException(status_code=404, detail="Answers not available")
        return __import__("r2_storage").proxy_response(ex.s_pdf, "application/pdf", "answers.pdf", False, sniff=True, force_proxy=True)
    ref = ex.q_pdf  # The engagement commit expires the ORM instance. Keep the authorized copy.
    _log_exam_action(db, exam_id, sp.id, "view")
    return __import__("r2_storage").proxy_response(ref, "application/pdf", "questions.pdf", False, sniff=True, force_proxy=True)


def _exam_sig_local(e):
    if getattr(e, "copy_group", None):
        return "cg:" + str(e.copy_group)
    import re as _r
    cl = _r.sub(r"\D", "", str(getattr(e, "class_name", "") or ""))
    return "|".join([_subj_norm(e.subject or ""), cl, (e.title or "").strip().lower(),
                     (e.chapter or "").strip().lower(), (e.test_type or "").strip().lower(),
                     str(getattr(e, "total_marks", 0) or 0)])


@router.get("/exam/{exam_id}/ranking")
def student_exam_ranking(exam_id: int, scope: str = "class",
                         db: Session = Depends(get_db), current_user=Depends(get_student)):
    from exam_rankings import student
    return student(db, exam_id, get_student_profile(current_user,db), scope)


# ================== STUDENT DPP PACKS ==================
@router.get("/dpp-packs")
def student_dpp_packs(batch: int = 0, gen: int = 0, db: Session = Depends(get_db), current_user=Depends(get_student)):
    """Mere subjects+class ke DPP packs + meri submission status. (BATCHED — no N+1:
    ~6 queries total instead of ~5 per pack.)"""
    from models import DppPack, DppAnswer, TeacherProfile, User
    from sqlalchemy import func as _func
    sp = get_student_profile(current_user, db)
    _ensure_batch_cols(db)
    batch = _resolve_student_batch(db, sp, batch)
    _apply_archive_gen(db, sp, gen, batch)
    my_cls = _class_digits(getattr(sp, "class_level", "")) or _class_digits(sp.class_name)
    _dsubs = _sel_batch_subjects(db, sp, batch)
    packs = (db.query(DppPack).options(defer(DppPack.questions), defer(DppPack.q_pdf), defer(DppPack.s_pdf))
             .filter(_dpp_visible_filter(db, sp, batch, _subj_scope_for(db, DppPack, _dsubs)))
             .order_by(DppPack.created_at.desc(), DppPack.id.desc()).all())
    # class filter first
    packs = [pk for pk in packs
             if not (my_cls and _class_digits(pk.class_name) and _class_digits(pk.class_name) != my_cls)]

    # DEDUP (student side): ek hi logical DPP ke multiple copies student ko EK hi card dikhe.
    # Copies aa sakti hain: (a) batch-scoped copy + uska GLOBAL twin (same title), (b) alag batch
    # copies jinme se ek se zyada student ke scope me match karein. Signature = subject+class+title+
    # chapter+part. Prefer: jis copy pe student ne SUBMIT kiya; warna uske OWN batch wali copy;
    # warna pehli. Submissions count = group ki saari copies ka sum (total across copies).
    _sig_s = _dpp_sig_local
    _mine_bids = set(_mine_batch_ids_expanded(db, sp, batch))
    _orig_ids = [pk.id for pk in packs]
    _ans_any = {}
    if _orig_ids:
        for _a in (db.query(DppAnswer).options(defer(DppAnswer.answer_b64)).filter(DppAnswer.pack_id.in_(_orig_ids),
                   DppAnswer.student_id == sp.id, DppAnswer.status != "staged")
                   .order_by(DppAnswer.submitted_at.desc(), DppAnswer.id.desc())):
            if _a.pack_id not in _ans_any:
                _ans_any[_a.pack_id] = _a
    _grp, _order = {}, []
    for pk in packs:
        _sg = (pk.teacher_id, _sig_s(pk))
        if _sg not in _grp:
            _grp[_sg] = []; _order.append(_sg)
        _grp[_sg].append(pk)
    _sig_ids = {sg: [p.id for p in lst] for sg, lst in _grp.items()}
    _sig_of, _deduped = {}, []
    for _sg in _order:
        _lst = _grp[_sg]
        if len(_lst) == 1:
            _chosen = _lst[0]
        else:
            _answered = [p for p in _lst if p.id in _ans_any]
            if _answered:
                _chosen = max(_answered, key=lambda p: (_ans_any[p.id].submitted_at or datetime.min, _ans_any[p.id].id))
            else:
                _own = [p for p in _lst if getattr(p, "batch_id", None) in _mine_bids]
                _chosen = _own[0] if _own else _lst[0]
        _sig_of[_chosen.id] = _sg
        _deduped.append(_chosen)
    packs = _deduped

    pack_ids = [pk.id for pk in packs]
    teacher_ids = list({pk.teacher_id for pk in packs if pk.teacher_id})

    # Photo presence is enough, even for teachers who uploaded large photos.
    tmap = {}
    if teacher_ids:
        for tid, name, has_photo in db.query(
                TeacherProfile.id, User.name,
                TeacherProfile.photo_b64.isnot(None) & (TeacherProfile.photo_b64 != "")
        ).outerjoin(User, User.id == TeacherProfile.user_id).filter(TeacherProfile.id.in_(teacher_ids)):
            tmap[tid] = (name or "", bool(has_photo))

    # BATCH 2: my latest answer — already fetched across ALL copies (_ans_any) during dedup.
    my_ans = _ans_any

    # BATCH 3: submission counts across ALL copies (so a deduped card ka count = total across copies)
    subs_map = {}
    if _orig_ids:
        for pid, cnt in (db.query(DppAnswer.pack_id, _func.count(DppAnswer.id))
                         .filter(DppAnswer.pack_id.in_(_orig_ids), DppAnswer.status != "staged")
                         .group_by(DppAnswer.pack_id)):
            subs_map[pid] = cnt

    # BATCH 4: questions-count + q_pdf/s_pdf existence (1 query, WITHOUT loading heavy blobs)
    meta = {}
    if pack_ids:
        dialect = db.get_bind().dialect.name
        # JSON_LENGTH is MySQL-only. A failed statement can poison a PostgreSQL
        # transaction, and per-row lazy fallback would retrieve both full PDFs.
        if dialect in ("mysql", "mariadb"):
            count_q = _func.json_length(DppPack.questions)
        elif dialect in ("postgresql", "sqlite"):
            from sqlalchemy import case
            typeof = _func.json_typeof if dialect == "postgresql" else _func.json_type
            count_q = case((typeof(DppPack.questions) == "array",
                            _func.json_array_length(DppPack.questions)), else_=0)
        else:
            count_q = DppPack.questions
        for pid, qn, has_q, has_s in db.query(
                DppPack.id, count_q,
                DppPack.q_pdf.isnot(None) & (DppPack.q_pdf != ""),
                DppPack.s_pdf.isnot(None) & (DppPack.s_pdf != "")
        ).filter(DppPack.id.in_(pack_ids)):
            meta[pid] = (len(qn) if isinstance(qn, list) else int(qn or 0), bool(has_q), bool(has_s))

    out = []
    for pk in packs:
        tname, thas_photo = tmap.get(pk.teacher_id, ("", False))
        ans = my_ans.get(pk.id)
        qn, has_qpdf, has_spdf = meta.get(pk.id, (0, False, False))
        _grp_ids = _sig_ids.get(_sig_of.get(pk.id, ""), [pk.id])
        out.append({"id": pk.id, "subject": pk.subject, "chapter": pk.chapter, "part": pk.part,
                    "submissions": sum(subs_map.get(i, 0) for i in _grp_ids),
                    "class_name": getattr(pk, "class_name", "") or "",
                    "title": pk.title, "medium": pk.medium, "source": pk.source,
                    "teacher": tname, "teacher_id": pk.teacher_id,
                    "has_teacher_photo": thas_photo,
                    "questions_n": qn,
                    "created_at": datetime.fromisoformat(ist_iso(pk.created_at)).strftime("%d %b %Y") if pk.created_at else None,
                    "created_ts": ist_iso(pk.created_at),
                    "has_questions": bool(has_qpdf or qn > 0),
                    "has_solution": has_spdf or (pk.source == "created" and qn > 0),
                    "my_status": (ans.status if ans else None),
                    "my_remarks": (ans.remarks if ans and ans.status == "checked" else None),
                    "my_checked_by": (ans.checked_by if ans and ans.status == "checked" else None),
                    "my_submitted_at": (datetime.fromisoformat(ist_iso(ans.submitted_at)).strftime("%d %b %Y") if ans and ans.submitted_at else None),
                    "can_resubmit": bool(ans and getattr(ans, "allow_resubmit", False)),
                    "submitted": bool(ans)})
    return {"packs": out}


# ===== DPP RANKING — sabse pehle submit karne wala rank #1 =====
def _dpp_sig_local(pk):
    """Signature identical across a DPP's batch-copies (subject+class+title+chapter+part)."""
    if getattr(pk, "copy_group", None):
        return "cg:" + str(pk.copy_group)
    import re as _r
    cl = _r.sub(r"\D", "", str(getattr(pk, "class_name", "") or ""))
    return "|".join([_subj_norm(pk.subject or ""), cl, (pk.title or "").strip().lower(),
                     (pk.chapter or "").strip().lower(), (pk.part or "").strip().lower()])


@router.get("/dpp-packs/{pack_id}/ranking")
def student_dpp_ranking(pack_id: int, scope: str = "class",
                        db: Session = Depends(get_db), current_user=Depends(get_student)):
    """Ranking — earliest submit = rank 1. scope=class (default): student ke APNE batch copy ki
    ranking. scope=all: jin-jin batches me ye DPP diya gaya un SABHI ka combined ranking (batch tag
    ke saath). Students ko sirf naam dikhte hain."""
    from models import DppPack, DppAnswer, StudentProfile, User, Batch
    sp = get_student_profile(current_user, db)
    pack_query = db.query(DppPack).options(defer(DppPack.questions), defer(DppPack.q_pdf), defer(DppPack.s_pdf))
    pk = _student_dpp_pack(db, sp, pack_id)
    scope = (scope or "class").lower()
    if scope == "all":
        from sqlalchemy import func as _sql_func
        sig = _dpp_sig_local(pk)
        sibs = pack_query.filter(
            DppPack.teacher_id == pk.teacher_id, DppPack.archive_gen_id == pk.archive_gen_id,
            DppPack.copy_group == pk.copy_group if pk.copy_group else
            _sql_func.lower(_sql_func.trim(DppPack.title)) == (pk.title or "").strip().lower()).all()
        pack_ids = [p.id for p in sibs if _dpp_sig_local(p) == sig] or [pk.id]
    else:
        pack_ids = [pk.id]
    from teacher_routes import _dpp_first_entries, _dpp_selection
    pack_batch = {}
    labels = {}
    if scope == "all":
        set_ids = set(pack_ids)
        copies = [p for p in sibs if p.id in set_ids]
        pack_batch = {p.id: p.batch_id for p in copies}
        if copies:
            _, labels, _ = _dpp_selection(db, copies, 0)
    rows = (db.query(DppAnswer.student_id, DppAnswer.pack_id, DppAnswer.status, DppAnswer.submitted_at)
            .filter(DppAnswer.pack_id.in_(pack_ids), DppAnswer.status != "staged")
            .order_by(DppAnswer.submitted_at.asc(), DppAnswer.id.asc()).all())
    rows = _dpp_first_entries(rows)
    # names in one query
    sids = {a.student_id for a in rows}
    nmap = {}
    if sids:
        for spr, nm in (db.query(StudentProfile.id, User.name)
                        .join(User, User.id == StudentProfile.user_id)
                        .filter(StudentProfile.id.in_(sids)).all()):
            nmap[spr] = nm or "Student"
    out = []
    for i, a in enumerate(rows):
        row = {"rank": i + 1, "name": nmap.get(a.student_id, "Student"),
               "submitted_at": datetime.fromisoformat(ist_iso(a.submitted_at)).strftime("%d %b %Y, %I:%M %p") if a.submitted_at else "",
               "status": a.status or "submitted",
               "me": bool(a.student_id == sp.id)}
        if scope == "all":
            bid = pack_batch.get(a.pack_id)
            row["batch"] = labels.get(bid) or "All students"
        out.append(row)
    return {"pack": {"id": pk.id, "title": pk.title or "DPP", "subject": pk.subject or "",
                     "chapter": pk.chapter or "", "part": pk.part or "",
                     "class_name": getattr(pk, "class_name", "") or ""},
            "scope": scope, "batches": (len(pack_ids) if scope == "all" else 1),
            "count": len(out), "rows": out, "me_id": sp.id}


# ===== DPP VIEW/DOWNLOAD TRACKING — teacher ke tracker ke liye =====
@router.post("/dpp-packs/{pack_id}/track")
def student_dpp_track(pack_id: int, payload: dict = Body(...),
                      db: Session = Depends(get_db), current_user=Depends(get_student)):
    """Student ne DPP view/download kiya — event note karo (15-min dedupe)."""
    from models import DppPack, DppEvent
    sp = get_student_profile(current_user, db)
    ev = str((payload or {}).get("event") or "").lower()
    if ev not in ("view", "download"):
        raise HTTPException(400, "event must be 'view' or 'download'")
    _student_dpp_pack(db, sp, pack_id)
    recent = (db.query(DppEvent)
              .filter(DppEvent.pack_id == pack_id, DppEvent.student_id == sp.id,
                      DppEvent.event == ev,
                      DppEvent.created_at >= datetime.utcnow() - timedelta(minutes=15))
              .first())
    if not recent:
        db.add(DppEvent(pack_id=pack_id, student_id=sp.id, event=ev))
        db.commit()
    return {"ok": True, "event": ev}


def _student_dpp_pack(db, sp, pack_id):
    """Direct links follow the same subject, class, batch and archive rules as the list.
    A link has no batch selector, so check enrolled batches only, preferring the exact one.
    Load the selected document lazily, after access and submission checks.
    """
    from models import DppPack
    pack = (db.query(DppPack)
            .options(defer(DppPack.questions), defer(DppPack.q_pdf), defer(DppPack.s_pdf))
            .filter(DppPack.id == pack_id).first())
    my_cls = _class_digits(getattr(sp, "class_level", "")) or _class_digits(sp.class_name)
    if pack and (not my_cls or not _class_digits(pack.class_name) or _class_digits(pack.class_name) == my_cls):
        subject = _subj_norm(pack.subject or "")
        enrolled = _enrolled_batches_ordered(db, sp)
        for bid in sorted(enrolled, key=lambda b: b != pack.batch_id) or [None]:
            if not subject or subject not in {_subj_norm(s) for s in _sel_batch_subjects(db, sp, bid)}:
                continue
            _apply_archive_gen(db, sp, pack.archive_gen_id, bid)
            if db.query(DppPack.id).filter(
                    DppPack.id == pack_id,
                    _dpp_visible_filter(db, sp, bid, [pack.subject])).first():
                return pack
    raise HTTPException(404, "DPP not found")


def _dpp_lock_student(db, sid):
    # Lock a row which exists even on first submission. All upload paths use
    # the same lock order, including retries from a second tab or mobile device.
    if db.get_bind().dialect.name == "sqlite":
        connection = db.connection()
        if not connection.connection.driver_connection.in_transaction:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
    if not db.query(StudentProfile.id).filter(StudentProfile.id == sid).with_for_update().first():
        raise HTTPException(404, "Student not found")


def _dpp_previous(db, pack_id, sid, *, lock=False, staged=False):
    from models import DppAnswer
    if lock:
        _dpp_lock_student(db, sid)
    query = db.query(DppAnswer).options(defer(DppAnswer.answer_b64)).filter(
        DppAnswer.pack_id == pack_id, DppAnswer.student_id == sid)
    rows = (query.with_for_update().populate_existing() if lock else query).all()
    if any(a.status != "staged" and not a.allow_resubmit for a in rows):
        raise HTTPException(403, "This DPP is already submitted. Ask your teacher to allow a re-upload.")
    return [a for a in rows if not staged or a.status == "staged"]


def _dpp_save_upload(db, pack_id, sid, raw, filename, *, staged, user_id):
    """Verify the new file first. A pending upload must not displace a final answer."""
    from models import DppAnswer, UserRole
    _dpp_previous(db, pack_id, sid)
    # No writes before this point. R2 may take several seconds to store,
    # verify and retry the upload. Return the read connection in the meantime.
    db.rollback()
    stored, extension = _store_answer_file(raw, filename)
    # Recheck access in a fresh transaction, then recheck the submission
    # under the existing lock before replacing anything.
    account = db.query(User.id).filter(User.id == user_id, User.role == UserRole.student,
                                       User.is_active.is_(True)).first()
    if account is None:
        raise HTTPException(403, "This account is unavailable.")
    profile = get_student_profile(account, db)
    if profile.id != sid or profile.blocked:
        raise HTTPException(403, "Student access has changed. Please reopen the paper.")
    _student_dpp_pack(db, profile, pack_id)
    stem = re.sub(r'[\x00-\x1f\x7f"\\/]', "-", filename.rsplit(".", 1)[0]).strip() or "answer"
    for prior in _dpp_previous(db, pack_id, sid, lock=True, staged=staged):
        db.delete(prior)
    answer = DppAnswer(pack_id=pack_id, student_id=sid, answer_b64=stored,
                       filename=stem[:235] + extension, submitted_at=datetime.utcnow(),
                       status="staged" if staged else "submitted")
    db.add(answer)
    db.flush()
    return answer.id


def _dpp_notice(pk, current_user, background_tasks):
    if background_tasks is not None and pk.teacher_id:
        background_tasks.add_task(_notify_submission, pk.teacher_id, pk.subject,
                                  pk.title or pk.subject or "DPP", current_user.name, pk.id)


def _store_answer_file(data, filename="dpp-answer.pdf"):
    """Answer-sheet ko R2 par SAHI content-type (magic bytes se) ke saath store karo + turant
    READ-AFTER-WRITE verify. Agar upload save nahi hua (network/storage blip) to ek retry, phir bhi
    fail ho to saaf error raise — isse DUD/adhoora file kabhi store nahi hoti (yahi 'Could not load'
    / corrupt-download ki asli jad thi). Caller ko stored value (URL/base64) milta hai."""
    R2 = __import__("r2_storage")
    ct = R2._sniff_ct(data)
    if not ct and data[:1024].lstrip().startswith(b"%PDF-"):
        ct = "application/pdf"
    if ct == "application/pdf" and (b"%PDF-" not in data[:1024] or b"%%EOF" not in data[-65536:]):
        raise HTTPException(400, "The PDF looks incomplete. Select the original PDF and retry.")
    if ct not in {"application/pdf", "image/jpeg", "image/png", "image/webp", "image/gif"}:
        raise HTTPException(400, "Select a PDF or a JPG, PNG, WebP or GIF photo of your answers.")
    ext = {"application/pdf": ".pdf", "image/jpeg": ".jpg", "image/png": ".png",
           "image/webp": ".webp", "image/gif": ".gif"}.get(ct, ".pdf")
    stored = R2.store_file_value(R2.new_key("dpp-answers", "answer" + ext), data, ct)
    if not R2.object_ok(stored):
        stored = R2.store_file_value(R2.new_key("dpp-answers", "answer" + ext), data, ct)  # ek retry
        if not R2.object_ok(stored):
            raise HTTPException(status_code=503,
                                detail="Upload abhi save nahi ho paaya (network/storage). Thodi der baad dobara submit karein — aapki purani submission safe hai.")
    return stored, ext


@router.post("/dpp-packs/{pack_id}/submit")
def student_dpp_submit(pack_id: int, file: UploadFile = File(...),
                       background_tasks: BackgroundTasks = None,
                       db: Session = Depends(get_db), current_user=Depends(get_student)):
    from models import DppPack, DppAnswer
    sp = get_student_profile(current_user, db)
    pk = _student_dpp_pack(db, sp, pack_id)
    data = file.file.read(25 * 1024 * 1024 + 1)
    if not data:
        raise HTTPException(status_code=400, detail="File is empty")
    if len(data) > 25 * 1024 * 1024:
        raise HTTPException(status_code=400,
                            detail="File bahut badi hai (25MB se zyada). Chhota PDF ya photo bhejo.")
    _student_id = sp.id
    _dpp_save_upload(db, pack_id, _student_id, data, file.filename or "dpp-answer.pdf",
                     staged=False, user_id=current_user.id)
    _dpp_notice(pk, current_user, background_tasks)
    db.commit()
    _expire_exam_progress(_student_id)
    return {"ok": True, "status": "submitted"}


@router.post("/dpp-packs/{pack_id}/stage")
def student_dpp_stage(pack_id: int, file: UploadFile = File(...),
                      db: Session = Depends(get_db), current_user=Depends(get_student)):
    """Staged upload: file select hote hi yahan aati hai (progress ke saath).
    Submit alag step hai (submit-staged) — isse slow net pe bhi upload reliable.
    Staged rows kahin count/display NAHI hote (status='staged' filtered)."""
    from models import DppPack, DppAnswer
    sp = get_student_profile(current_user, db)
    pk = _student_dpp_pack(db, sp, pack_id)
    data = file.file.read(25 * 1024 * 1024 + 1)
    if not data:
        raise HTTPException(status_code=400, detail="File is empty")
    if len(data) > 25 * 1024 * 1024:
        raise HTTPException(status_code=400,
                            detail="File bahut badi hai (25MB se zyada). Chhota PDF ya photo bhejo.")
    aid = _dpp_save_upload(db, pack_id, sp.id, data, file.filename or "dpp-answer.pdf",
                           staged=True, user_id=current_user.id)
    db.commit()
    return {"ok": True, "answer_id": aid, "size_kb": round(len(data) / 1024)}


@router.post("/dpp-packs/{pack_id}/stage-json")
def student_dpp_stage_json(pack_id: int, data: dict = Body(...),
                           db: Session = Depends(get_db), current_user=Depends(get_student)):
    """Stage via JSON/base64 — kuch networks/antivirus multipart uploads ko rok dete
    hain, lekin JSON POST har jagah chalta hai (DPP create bhi JSON hi hota hai).
    Frontend XHR se bhejta hai taaki upload progress % bhi dikhe."""
    from models import DppPack, DppAnswer
    sp = get_student_profile(current_user, db)
    pk = _student_dpp_pack(db, sp, pack_id)
    raw = (data or {}).get("file_b64") or ""
    if not isinstance(raw, str) or len(raw) > 35_000_000:
        raise HTTPException(400, "Choose a file up to 25 MB.")
    if raw.startswith("data:") and "," in raw[:80]:           # dataURL prefix ho to hatao
        raw = raw.split(",", 1)[1]
    try:
        blob = base64.b64decode(raw, validate=True)
    except Exception:
        raise HTTPException(status_code=400, detail="File data corrupt hai — dobara try karo.")
    if not blob:
        raise HTTPException(status_code=400, detail="File is empty")
    if len(blob) > 25 * 1024 * 1024:
        raise HTTPException(status_code=400,
                            detail="File bahut badi hai (25MB se zyada). Chhota PDF ya photo bhejo.")
    filename = str((data or {}).get("filename") or "dpp-answer.pdf")
    aid = _dpp_save_upload(db, pack_id, sp.id, blob, filename, staged=True, user_id=current_user.id)
    db.commit()
    return {"ok": True, "answer_id": aid, "size_kb": round(len(blob) / 1024)}


@router.post("/dpp-packs/{pack_id}/chunk")
def student_dpp_chunk(pack_id: int, data: dict = Body(...),
                      db: Session = Depends(get_db), current_user=Depends(get_student)):
    """Ek chunk receive karo. Slow/strict network pe bada single upload mar jata hai —
    chhote chunks hamesha pahunchte hain. Idempotent: same idx dobara aaye to overwrite.
    idx=0 pe naya upload shuru — purane upload ke chunks saaf."""
    from models import DppPack, DppAnswer, DppChunk
    sp = get_student_profile(current_user, db)
    pk = _student_dpp_pack(db, sp, pack_id)
    try:
        ukey = str(data.get("upload_key") or "")[:64]
        idx = int(data.get("idx"))
        total = int(data.get("total_chunks"))
        part = str(data.get("data") or "")
        fname = str(data.get("filename") or "dpp-answer.pdf")[:240]
    except Exception:
        raise HTTPException(status_code=400, detail="Bad chunk data")
    if not ukey:
        raise HTTPException(status_code=400, detail="Bad chunk data")
    if idx == -1:
        # connectivity probe (chhota sa test POST) — store kuch nahi, sirf
        # confirm karta hai ki device/network se POST server tak pahunch raha hai
        return {"ok": True, "probe": True}
    if not part:
        raise HTTPException(status_code=400, detail="Bad chunk data")
    # total=-1 => adaptive mode: final count assemble ke time client bhejega
    if idx < 0 or idx > 3999 or (total != -1 and (total < 1 or total > 4000 or idx >= total)):
        raise HTTPException(status_code=400, detail="Bad chunk index")
    if len(part) > 2_500_000:      # ~1.8MB binary se zyada chunk nahi hona chahiye
        raise HTTPException(status_code=400, detail="Chunk too large")
    _dpp_previous(db, pack_id, sp.id, lock=True)
    from sqlalchemy import func as _f
    size = db.query(_f.sum(_f.length(DppChunk.data))).filter(
        DppChunk.pack_id == pack_id, DppChunk.student_id == sp.id,
        DppChunk.upload_key == ukey, DppChunk.idx != idx).scalar() or 0
    if size + len(part) > 34_952_536:
        raise HTTPException(400, "Choose a file up to 25 MB.")
    if idx == 0:
        # naya upload — is pack+student ke PURANE sab chunks saaf
        db.query(DppChunk).filter(DppChunk.pack_id == pack_id,
                                  DppChunk.student_id == sp.id,
                                  DppChunk.upload_key != ukey).delete(synchronize_session=False)
    row = (db.query(DppChunk)
           .filter(DppChunk.pack_id == pack_id, DppChunk.student_id == sp.id,
                   DppChunk.upload_key == ukey, DppChunk.idx == idx).first())
    if row:
        row.data = part; row.filename = fname; row.total = total
    else:
        db.add(DppChunk(pack_id=pack_id, student_id=sp.id, upload_key=ukey,
                        idx=idx, total=total, filename=fname, data=part))
    db.commit()
    got = (db.query(DppChunk)
           .filter(DppChunk.pack_id == pack_id, DppChunk.student_id == sp.id,
                   DppChunk.upload_key == ukey).count())
    return {"ok": True, "received": got}


@router.post("/dpp-packs/{pack_id}/assemble")
def student_dpp_assemble(pack_id: int, data: dict = Body(...),
                         background_tasks: BackgroundTasks = None,
                         db: Session = Depends(get_db), current_user=Depends(get_student)):
    """Saare chunks jodkar final DppAnswer (submitted) banao — replace semantics."""
    from models import DppPack, DppAnswer, DppChunk
    sp = get_student_profile(current_user, db)
    pk = _student_dpp_pack(db, sp, pack_id)
    ukey = str((data or {}).get("upload_key") or "")[:64]
    try:
        total = int((data or {}).get("total_chunks"))
    except Exception:
        total = 0
    _dpp_previous(db, pack_id, sp.id)
    if not ukey or total < 1 or total > 4000:
        raise HTTPException(400, "Invalid upload.")
    from sqlalchemy import func as _f
    size = db.query(_f.sum(_f.length(DppChunk.data))).filter(
        DppChunk.pack_id == pack_id, DppChunk.student_id == sp.id, DppChunk.upload_key == ukey).scalar()
    if (size or 0) > 34_952_536:
        raise HTTPException(400, "Choose a file up to 25 MB.")
    rows = (db.query(DppChunk)
            .filter(DppChunk.pack_id == pack_id, DppChunk.student_id == sp.id,
                    DppChunk.upload_key == ukey)
            .order_by(DppChunk.idx).all())
    if len(rows) != total or any(r.idx != i or r.total not in (-1, total) for i, r in enumerate(rows)):
        raise HTTPException(status_code=400,
                            detail="Upload adhura hai — file dobara select karke poora upload hone do.")
    try:
        blob = base64.b64decode("".join(r.data for r in rows), validate=True)
    except Exception:
        raise HTTPException(status_code=400, detail="File data corrupt hai — dobara try karo.")
    if not blob:
        raise HTTPException(status_code=400, detail="File is empty")
    if len(blob) > 25 * 1024 * 1024:
        for r in rows:
            db.delete(r)
        db.commit()
        raise HTTPException(status_code=400,
                            detail="File bahut badi hai (25MB se zyada). Chhota PDF ya photo bhejo.")
    fname = (str((data or {}).get("filename") or rows[0].filename or "dpp-answer.pdf"))[:240]
    _student_id = sp.id
    chunk_ids = [r.id for r in rows]
    _dpp_save_upload(db, pack_id, _student_id, blob, fname, staged=False, user_id=current_user.id)
    _dpp_notice(pk, current_user, background_tasks)
    # The read transaction expired the original ORM objects. Remove just the
    # assembled chunks, without reloading each file fragment on flush.
    for start in range(0, len(chunk_ids), 500):
        db.query(DppChunk).filter(
            DppChunk.pack_id == pack_id, DppChunk.student_id == _student_id,
            DppChunk.upload_key == ukey, DppChunk.id.in_(chunk_ids[start:start + 500])
        ).delete(synchronize_session=False)
    db.commit()
    _expire_exam_progress(_student_id)
    return {"ok": True, "status": "submitted", "size_kb": round(len(blob) / 1024)}


@router.post("/dpp-packs/{pack_id}/submit-staged")
def student_dpp_submit_staged(pack_id: int, data: dict = Body(...),
                              background_tasks: BackgroundTasks = None,
                              db: Session = Depends(get_db), current_user=Depends(get_student)):
    """Staged upload ko final submit karo — INSTANT (file server pe pahunch chuki hai)."""
    from models import DppPack, DppAnswer
    sp = get_student_profile(current_user, db)
    pk = _student_dpp_pack(db, sp, pack_id)
    try:
        aid = int((data or {}).get("answer_id") or 0)
    except Exception:
        aid = 0
    _dpp_lock_student(db, sp.id)
    a = (db.query(DppAnswer).options(defer(DppAnswer.answer_b64))
         .filter(DppAnswer.id == aid, DppAnswer.pack_id == pack_id,
                 DppAnswer.student_id == sp.id)
         .populate_existing().with_for_update().first())
    # A lost success response may lead to one retry of the same answer ID.
    if a and a.status in ("submitted", "checked"):
        return {"ok": True, "status": a.status}
    if not a or a.status != "staged":
        raise HTTPException(status_code=404,
                            detail="Upload nahi mila — file dobara select karke upload complete karo.")
    # Re-read permission under lock. Rank by actual confirmation, not file selection.
    for prior in _dpp_previous(db, pack_id, sp.id, lock=True):
        if prior.id != a.id:
            db.delete(prior)
    a.status = "submitted"
    a.submitted_at = datetime.utcnow()
    _dpp_notice(pk, current_user, background_tasks)
    a.allow_resubmit = False   # ek baar ka allowance — use hote hi reset
    _student_id = sp.id
    db.commit()
    _expire_exam_progress(_student_id)
    return {"ok": True, "status": "submitted"}


@router.get("/dpp-packs/{pack_id}/questions")
def student_dpp_questions(pack_id: int, db: Session = Depends(get_db),
                          current_user=Depends(get_student)):
    """Created DPP ka interactive view — questions (model answers SIRF submit ke baad).
    Har question pe Raise Doubt hota hai frontend me."""
    from models import DppPack, DppAnswer
    sp = get_student_profile(current_user, db)
    pk = _student_dpp_pack(db, sp, pack_id)
    _ans = (db.query(DppAnswer).options(defer(DppAnswer.answer_b64))
            .filter(DppAnswer.pack_id == pack_id, DppAnswer.student_id == sp.id,
                    DppAnswer.status != "staged")
            .first())
    submitted = _ans is not None
    can_re = bool(_ans and getattr(_ans, "allow_resubmit", False))
    from teacher_routes import _dpp_sort_questions
    qs = []
    for i, q in enumerate(_dpp_sort_questions(pk.questions, getattr(pk, "arrange", None)), 1):
        item = {"qno": i, "q": q.get("q") or "", "q_hi": q.get("q_hi") or "",
                "image": q.get("image"), "alt_image": q.get("alt_image")}
        if submitted:
            item.update({"model": q.get("model") or "", "model_hi": q.get("model_hi") or "",
                         "model_image": q.get("model_image")})
        qs.append(item)
    tname = ""
    tph = False
    try:
        teacher = db.query(
            User.name, TeacherProfile.photo_b64.isnot(None) & (TeacherProfile.photo_b64 != "")
        ).select_from(TeacherProfile).outerjoin(User, User.id == TeacherProfile.user_id).filter(
            TeacherProfile.id == pk.teacher_id).first()
        if teacher:
            tname, tph = teacher[0] or "", bool(teacher[1])
    except Exception:
        pass
    return {"id": pk.id, "title": pk.title, "subject": pk.subject, "chapter": pk.chapter,
            "part": pk.part, "class_name": pk.class_name, "medium": pk.medium, "teacher": tname, "source": pk.source,
            "teacher_id": pk.teacher_id, "has_teacher_photo": tph,
            "submitted": submitted, "can_resubmit": can_re, "questions": qs}


@router.post("/dpp-packs/{pack_id}/doubt")
def student_dpp_raise_doubt(pack_id: int, data: dict = Body(...), db: Session = Depends(get_db),
                            current_user=Depends(get_student)):
    """DPP ke kisi question pe doubt — seedha DPP teacher ke doubt section me.
    Screenshot ki zaroorat nahi: question ka text (+ image) automatically attach hota hai."""
    from models import DppPack
    sp = get_student_profile(current_user, db)
    pk = _student_dpp_pack(db, sp, pack_id)
    try:
        qno = int(data.get("qno") or 0)
    except Exception:
        qno = 0
    if qno < 1:
        raise HTTPException(status_code=400, detail="Question number daalo")
    note = (data.get("note") or "").strip()
    from teacher_routes import _dpp_sort_questions
    qs = _dpp_sort_questions(pk.questions, getattr(pk, "arrange", None))
    if pk.source == "created" and qno > len(qs) and not data.get("image_b64"):
        raise HTTPException(400, "Choose a question from this DPP.")
    qtext, qimg, mime = "", None, None
    if pk.source == "created" and qno <= len(qs):
        q = qs[qno - 1]
        qtext = (q.get("q") or q.get("q_hi") or "").strip()
        qimg = q.get("image")
    # A selected crop takes priority over the question's original figure.
    crop = data.get("image_b64")
    qimg = crop or qimg
    filename = None
    head = "DPP '%s' — Question %d" % (pk.title or "DPP", qno)
    if qtext:
        head += ":\n" + qtext
    if note:
        head += "\n\nStudent's doubt: " + note
    topic = ("DPP: " + (pk.title or "")) + ((" (" + pk.chapter + ")") if pk.chapter else "")
    sid, tid, subject, title = sp.id, pk.teacher_id, (pk.subject or "")[:60], pk.title
    student_name = current_user.name
    if qimg:
        import r2_storage as storage
        # Release MySQL before processing or uploading the image. Only the
        # assigned question can supply an existing school-hosted figure.
        db.rollback()
        base = storage._cfg()["public_url"]
        existing = (not crop and base and isinstance(qimg, str) and
                    re.fullmatch(re.escape(base) + r"/(?:exam-q|doubt-img)/[0-9A-Fa-f]{16,32}\.(jpg|jpeg|png|webp|gif)", qimg))
        if existing:
            ext = existing.group(1)
            mime = "image/" + ("jpeg" if ext == "jpg" else ext)
            filename = "question." + ext
        else:
            raw, mime, ext = storage.decode_image_upload(qimg, (4 if crop else 20) * 1024 * 1024)
            filename = "question." + ext
            qimg = storage.store_file_value(storage.new_key("doubt-img", filename), raw, mime)
    tp = db.query(TeacherProfile).filter(TeacherProfile.id == tid).first()
    doubt = Doubt(student_id=sid, teacher_id=(tp.id if tp else None),
                  subject=subject, topic=topic[:200], question=head,
                  image_b64=qimg, attach_mime=mime, attach_name=filename)
    db.add(doubt)
    if tp and tp.user:
        notify(db, tp.user_id, "DPP Doubt — %s" % student_name,
               "%s | Q%d | %s" % (title, qno, (note or qtext)[:100]), "new_doubt")
    db.commit()
    db.refresh(doubt)
    return {"id": doubt.id,
            "message": "Doubt sent" + (" to %s" % tp.user.name if tp and tp.user else "") + "!"}


@router.get("/dpp-packs/{pack_id}/file")
def student_dpp_file(pack_id: int, kind: str = "q", med: str = "", db: Session = Depends(get_db),
                     current_user=Depends(get_student), direct: bool = False):
    """kind=q -> questions PDF (hamesha); kind=s -> solutions PDF (SIRF submit ke baad)."""
    from models import DppPack, DppAnswer
    sp = get_student_profile(current_user, db)
    pk = _student_dpp_pack(db, sp, pack_id)
    if kind not in ("q", "s"):
        raise HTTPException(400, "Choose questions or solutions.")
    if kind == "s":
        ans = (db.query(DppAnswer.id)
               .filter(DppAnswer.pack_id == pack_id, DppAnswer.student_id == sp.id,
                       DppAnswer.status != "staged").first())
        if not ans:
            raise HTTPException(status_code=403, detail="Submit your DPP first to view the solution")
    blob = None
    if pk.source == "created" and pk.questions:
        # created pack: hamesha FRESH premium PDF banao (naya format + teacher photo)
        # — purana cache fallback hi rahega. med = student ka chosen medium.
        try:
            import teacher_routes as _TR
            blob = _TR._dpp_build_pdf(db, pk, kind, (med or pk.medium))
        except Exception:
            blob = None
    if not blob:
        blob = pk.s_pdf if kind == "s" else pk.q_pdf
    # Upload already optimized the file. Never run PyMuPDF or rewrite a stored upload on GET.
    if not blob:
        raise HTTPException(status_code=404, detail="File not available")
    fname = (pk.title or "DPP").replace("/", "-") + ("-solutions.pdf" if kind == "s" else "-questions.pdf")
    # HTTP headers latin-1 hote hain — curly quotes/dashes ascii me badlo, baaki non-latin-1 drop karo
    fname = (fname.replace("\u2019", "'").replace("\u2018", "'")
                  .replace("\u201c", '"').replace("\u201d", '"')
                  .replace("\u2013", "-").replace("\u2014", "-"))
    fname = fname.encode("latin-1", "ignore").decode("latin-1") or "DPP.pdf"
    fname = re.sub(r'[\x00-\x1f\x7f"\\/]', "-", _hsafe(fname))
    # Scope and solution gating always run first. Created PDFs can depend on
    # the student and medium, so only sign the original, stored uploads.
    uploaded = pk.source != "created"
    db.rollback()
    import r2_storage as storage
    if direct and uploaded:
        url = storage.signed_dpp_download(blob)
        if url:
            from fastapi.responses import JSONResponse
            return JSONResponse({"url": url}, headers={"Cache-Control": "private, no-store",
                "X-MVS-Download": "r2", "Referrer-Policy": "no-referrer"})
    return storage.proxy_response(blob, "application/pdf", fname, True, sniff=True, force_proxy=True)


@router.get("/batch-board")
def student_batch_board(batch: int = 0, db: Session = Depends(get_db), current_user=Depends(get_student)):
    """Batch-wise XP leaderboard for the student's Progress page —
    podium top 3 + full ranked list (click -> comparison + suggestions)."""
    from models import User as _User, StudentBatch, Batch
    sp = get_student_profile(current_user, db)
    _ensure_batch_cols(db)
    batch = _resolve_student_batch(db, sp, batch)
    xp_map = _cached_xp_map(db)
    # Rank within the SELECTED batch: its enrolled students (StudentBatch). Falls back to the
    # student's batch_name so single-batch/legacy students are unaffected.
    my_batch = sp.batch_name or ""
    member_ids = None
    if batch:
        try:
            b = db.query(Batch.name).filter(Batch.id == batch).first()
            if b:
                my_batch = b.name or my_batch
            member_ids = [r[0] for r in db.query(StudentBatch.student_id)
                          .filter(StudentBatch.batch_id == batch).distinct().all()]
            if sp.id not in member_ids:
                member_ids.append(sp.id)
        except Exception:
            member_ids = None
    # sirf id + naam + has_photo (photo BLOB load nahi, user N+1 nahi)
    q = db.query(StudentProfile.id, _User.name, (StudentProfile.photo_b64.isnot(None)).label("hp")).join(_User, StudentProfile.user_id == _User.id)
    if member_ids:
        mates = q.filter(StudentProfile.id.in_(member_ids)).all()
    elif my_batch:
        mates = q.filter(StudentProfile.batch_name == my_batch).all()
    else:
        mates = q.filter(StudentProfile.id == sp.id).all()
    rows = []
    for mid, mname, hp in mates:
        rows.append({"id": mid, "name": (mname or "") or "Student",
                     "xp": int(xp_map.get(mid, 0) or 0),
                     "has_photo": bool(hp), "me": mid == sp.id})
    rows.sort(key=lambda r: (-r["xp"], r["name"].lower()))
    for i, r in enumerate(rows, 1):
        r["rank"] = i
    me = next((r for r in rows if r["me"]), None)
    return {"batch": my_batch, "total": len(rows), "me": me, "rows": rows}


import time as _stu_perf_time
_STU_PERF_CACHE = {}
_STU_PERF_TTL = 30   # seconds — lakhs students par heavy endpoint ko fast rakhta hai


@router.get("/performance")
def student_performance(batch: int = 0, db: Session = Depends(get_db), current_user=Depends(get_student), summary: bool = False):
    """Everything the Academic Performance Dashboard needs, all from real data."""
    from models import Material, MaterialView, TimetableEntry
    sp = get_student_profile(current_user, db)
    _ensure_batch_cols(db)
    batch = _resolve_student_batch(db, sp, batch)
    # short-TTL cache (per student+batch) — repeated polls/re-renders recompute na karein
    _ck = (sp.id, batch)
    _ce = _STU_PERF_CACHE.get(_ck)
    if _ce and (_stu_perf_time.time() - _ce[0]) < _STU_PERF_TTL:
        if summary:
            return {key: _ce[1][key] for key in ("lectures", "dpp", "tests")}
        return _ce[1]
    subs = _sel_batch_subjects(db, sp, batch)
    today = ist_today()


    # ---- lectures & verification
    lecs = db.query(Lecture.id, Lecture.subject, Lecture.chapter).filter(
        Lecture.is_active.is_(True), Lecture.subject.in_(subs),
        _lecture_scope(db, sp, batch=batch)).all() if subs else []
    lec_ids = [l.id for l in lecs]
    my_verifs = db.query(LectureVerification.lecture_id, LectureVerification.status).filter(
        LectureVerification.student_id == sp.id).all()
    verified_ids = set(v.lecture_id for v in my_verifs if v.status == "verified")
    lectures_total = len(lecs)
    lectures_verified = sum(1 for lid in lec_ids if lid in verified_ids)
    # OVERRIDE: lecture-verify feature hat gaya -> ab "Chapters Done" syllabus tracker ke
    # mark-done chapters se aati hai (yehi XP/ranking bhi banati hai).
    try:
        import json as _json2
        from sqlalchemy import text as _t2
        _cd = 0; _ct = 0
        for _dn, _sel in db.execute(_t2("SELECT done, selected FROM chapter_plans WHERE student_id=:sid"), {"sid": sp.id}):
            try: _cd += len(_json2.loads(_dn) if _dn else [])
            except Exception: pass
            try: _ct += len(_json2.loads(_sel) if _sel else [])
            except Exception: pass
        lectures_verified = _cd
        lectures_total = _ct if _ct else lectures_total
    except Exception:
        pass

    # ---- DPP & tests (real)
    answers = db.query(Material.parent_id).filter(
        Material.student_id == sp.id, Material.material_type == "answer").all()
    done_parents = set(a.parent_id for a in answers if a.parent_id)
    dpps = db.query(Material.id, Material.subject).filter(Material.subject.in_(subs), _mat_batch_filter(db, sp, batch), Material.material_type == "dpp").all() if subs else []
    dpp_total = len(dpps); dpp_done = sum(1 for m in dpps if m.id in done_parents)
    # new DPP packs (v42+) bhi count karo — warna stats 0/0 dikhta hai
    try:
        from models import DppPack, DppAnswer
        my_cls = _class_digits(getattr(sp, "class_level", "")) or _class_digits(sp.class_name)
        signatures = {}
        if subs:
            for pk in db.query(DppPack.id, DppPack.teacher_id, DppPack.subject, DppPack.class_name, DppPack.title, DppPack.chapter, DppPack.part, DppPack.copy_group).filter(
                    _dpp_visible_filter(db, sp, batch, _subj_scope_for(db, DppPack, subs))).all():
                pk_cls = _class_digits(pk.class_name)
                if my_cls and pk_cls and pk_cls != my_cls:
                    continue
                signatures[pk.id] = (pk.teacher_id, _dpp_sig_local(pk))
        answered_ids = set(a.pack_id for a in db.query(DppAnswer.pack_id).filter(
            DppAnswer.student_id == sp.id, DppAnswer.status != "staged").all())
        dpp_total += len(set(signatures.values()))
        dpp_done += len({signatures[x] for x in answered_ids if x in signatures})
    except Exception:
        pass

    exams, attempts = _student_exam_cards(db, sp, batch)
    exams_by_id = {ex.id: ex for ex in exams}
    visible = [a for eid, a in attempts.items() if eid in exams_by_id
               and a.status and a.status != "not_attempted"]
    graded = [a for a in visible if a.status == "graded"]
    test_total = len(exams)
    test_done = len(visible)
    pct_list = []
    for a in graded:
        ex = exams_by_id[a.exam_id]
        if ex.total_marks:
            pct_list.append(min(100, round((a.total_awarded or 0) / ex.total_marks * 100)))
    avg_test = round(sum(pct_list) / len(pct_list)) if pct_list else 0

    # Snapshot cards do not need a second ranking, a 120-day calendar, badges
    # or writes to the full dashboard's rank history. The full API stays intact.
    if summary:
        return {
            "lectures": {"verified": lectures_verified, "total": lectures_total,
                         "pct": round(lectures_verified * 100 / lectures_total) if lectures_total else 0},
            "dpp": {"done": dpp_done, "total": dpp_total,
                    "pct": round(dpp_done * 100 / dpp_total) if dpp_total else 0},
            "tests": {"done": test_done, "total": test_total,
                      "attempt_pct": round(test_done * 100 / test_total) if test_total else 0,
                      "avg_score": avg_test, "graded": len(graded)}
        }

    st = _get_stats(db, sp.id)
    # ---- materials read
    viewed = set()
    try:
        for v in db.query(MaterialView).filter(MaterialView.student_id == sp.id).all():
            viewed.add(v.material_id)
    except Exception:
        pass
    notes = db.query(Material).options(defer(Material.content_b64)).filter(Material.subject.in_(subs), _mat_batch_filter(db, sp, batch), Material.material_type == "notes").all() if subs else []
    learn = notes + dpps
    read_pct = round(len([m for m in learn if m.id in viewed]) * 100 / len(learn)) if learn else 0

    # ---- subject-wise progress (blend of verified lectures + dpp done + notes read)
    subj_prog = []
    radar = []
    for sub in subs:
        s_lecs = [l for l in lecs if l.subject == sub]
        s_lec_v = sum(1 for l in s_lecs if l.id in verified_ids)
        s_dpp = [m for m in dpps if m.subject == sub]
        s_dpp_d = sum(1 for m in s_dpp if m.id in done_parents)
        s_notes = [m for m in notes if m.subject == sub]
        s_notes_r = sum(1 for m in s_notes if m.id in viewed)
        parts = []
        if s_lecs: parts.append(s_lec_v / len(s_lecs))
        if s_dpp: parts.append(s_dpp_d / len(s_dpp))
        if s_notes: parts.append(s_notes_r / len(s_notes))
        pct = round(sum(parts) / len(parts) * 100) if parts else 0
        subj_prog.append({"subject": sub, "pct": pct,
                          "lectures": "%d/%d" % (s_lec_v, len(s_lecs)),
                          "dpp": "%d/%d" % (s_dpp_d, len(s_dpp))})
        radar.append({"subject": sub, "value": pct})

    # ---- chapter completion cards (per subject/chapter, from lectures)
    chapters = {}
    for l in lecs:
        key = (l.subject, l.chapter or "General")
        c = chapters.setdefault(key, {"subject": l.subject, "chapter": l.chapter or "General",
                                      "total": 0, "done": 0})
        c["total"] += 1
        if l.id in verified_ids:
            c["done"] += 1
    chapter_cards = []
    for c in chapters.values():
        c["pct"] = round(c["done"] * 100 / c["total"]) if c["total"] else 0
        chapter_cards.append(c)
    chapter_cards.sort(key=lambda x: (-x["pct"], x["subject"]))

    # ---- overall progress + academic health score (weighted, 0-100)
    lec_pct = round(lectures_verified * 100 / lectures_total) if lectures_total else 0
    dpp_pct = round(dpp_done * 100 / dpp_total) if dpp_total else 0
    test_attempt_pct = round(test_done * 100 / test_total) if test_total else 0
    overall = round((lec_pct + dpp_pct + test_attempt_pct + read_pct) / 4)
    # health score = weighted mix incl. consistency & test quality
    consistency = min(100, (getattr(st, "streak", 0) or 0) * 12)
    health = round(0.30 * lec_pct + 0.20 * dpp_pct + 0.20 * avg_test +
                   0.15 * read_pct + 0.15 * consistency)
    health = max(0, min(100, health))
    health_label = ("Excellent" if health >= 80 else "Good" if health >= 60
                    else "Needs Work" if health >= 40 else "At Risk")

    # All charts share one grouped query instead of four overlapping scans.
    from sqlalchemy import func as _func
    cal_start = today - timedelta(days=119)
    day_xp = {str(day): xp or 0 for day, xp in db.query(
        ActivityLog.day, _func.sum(ActivityLog.xp)
    ).filter(ActivityLog.student_id == sp.id, ActivityLog.day >= cal_start)
        .group_by(ActivityLog.day).all()}

    def series(days):
        start = today - timedelta(days=days - 1)
        out = []
        for i in range(days):
            d = start + timedelta(days=i)
            out.append({"label": d.strftime("%d/%m"), "value": day_xp.get(str(d), 0)})
        return out
    graphs = {"weekly": series(7), "monthly": series(30), "quarterly": series(90)}

    calendar = []
    for i in range(120):
        d = cal_start + timedelta(days=i)
        xp = day_xp.get(str(d), 0)
        lvl = 0 if xp == 0 else 1 if xp < 20 else 2 if xp < 40 else 3 if xp < 70 else 4
        calendar.append({"date": str(d), "level": lvl})

    # ---- ranks + movement
    ranks = _compute_ranks(db, sp)
    movement = None
    if st.prev_rank and ranks["overall_rank"]:
        movement = st.prev_rank - ranks["overall_rank"]  # +ve = moved up
    # store current as prev for next time (rank movement tracker)
    st.prev_rank = ranks["overall_rank"]

    # ---- badges (unlocked list with meta)
    have = set(st.badges or [])
    badges = [{"key": k, "name": n, "desc": d, "earned": (k in have)} for (k, n, d) in _BADGES]

    # ---- activity timeline
    acts = db.query(ActivityLog).filter(ActivityLog.student_id == sp.id).order_by(
        ActivityLog.created_at.desc()).limit(10).all()
    timeline = [{"kind": a.kind, "text": a.text, "xp": a.xp, "when": str(a.created_at)[:16]} for a in acts]

    # ---- upcoming targets (nudges from real gaps)
    targets = []
    pend_lec = lectures_total - lectures_verified
    if pend_lec > 0:
        targets.append({"text": "Verify %d pending lecture%s" % (pend_lec, "s" if pend_lec != 1 else ""), "kind": "lecture"})
    if (dpp_total - dpp_done) > 0:
        targets.append({"text": "Complete %d DPP%s" % (dpp_total - dpp_done, "s" if (dpp_total - dpp_done) != 1 else ""), "kind": "dpp"})
    if (test_total - test_done) > 0:
        targets.append({"text": "Attempt %d test%s" % (test_total - test_done, "s" if (test_total - test_done) != 1 else ""), "kind": "test"})
    if (st.streak or 0) < 7:
        targets.append({"text": "Reach a 7-day streak (%d/7)" % (st.streak or 0), "kind": "streak"})
    if not targets:
        targets.append({"text": "You're all caught up - keep the streak alive!", "kind": "done"})

    # ---- AI-style insights (rule-based, no API cost)
    insights = []
    if lectures_total and lec_pct < 50:
        insights.append("Aap ne sirf %d%% lectures verify kiye hain - regular verification se ranking tezi se badhegi." % lec_pct)
    if avg_test and avg_test < 50 and pct_list:
        insights.append("Test average %d%% hai. Weak chapters revise karke dobara attempt karein." % avg_test)
    if (st.streak or 0) >= 3:
        insights.append("Bahut badhiya! %d-din ki streak chal rahi hai - rozana thoda padhke isse aur lamba karein." % st.streak)
    if subj_prog:
        weakest = min(subj_prog, key=lambda x: x["pct"])
        if weakest["pct"] < 60:
            insights.append("%s sabse peeche hai (%d%%). Is week ka focus %s pe rakhein." % (weakest["subject"], weakest["pct"], weakest["subject"]))
    if not insights:
        insights.append("Aap consistent ja rahe hain - isi tarah rozana thoda-thoda karke top rank ki taraf badhein!")

    db.commit()  # persist prev_rank + any badge/stat touch

    _result = {
        "health": {"score": health, "label": health_label},
        "overall_pct": overall,
        "xp": st.xp or 0, "streak": st.streak or 0, "best_streak": st.best_streak or 0,
        "level": (st.xp or 0) // 100 + 1,
        "subject_progress": subj_prog,
        "graphs": graphs,
        "chapter_cards": chapter_cards[:12],
        "lectures": {"verified": lectures_verified, "total": lectures_total, "pct": lec_pct},
        "dpp": {"done": dpp_done, "total": dpp_total, "pct": dpp_pct},
        "tests": {"done": test_done, "total": test_total, "attempt_pct": test_attempt_pct,
                  "avg_score": avg_test, "graded": len(graded)},
        "leaderboard": ranks,
        "rank_movement": movement,
        "calendar": calendar,
        "badges": badges,
        "radar": radar,
        "timeline": timeline,
        "targets": targets,
        "insights": insights,
    }
    _STU_PERF_CACHE[_ck] = (_stu_perf_time.time(), _result)
    if len(_STU_PERF_CACHE) > 4000:
        _cut = _stu_perf_time.time() - _STU_PERF_TTL
        for _k in [k for k, v in _STU_PERF_CACHE.items() if v[0] < _cut]:
            _STU_PERF_CACHE.pop(_k, None)
    return _result

# ==================================================================
#  MANISH VERMA CLASSES — LIVE PLAY STORE INFO
#  Play Store listing se rating/reviews/downloads/icon nikaal ke 12h
#  cache karte hain. Scrape fail ho to known values fallback.
# ==================================================================
import re as _re
import time as _time

_APP_INFO_CACHE = {"at": 0, "data": None}
_APP_PKG = "com.manish.verma.classes"
_APP_FALLBACK = {"name": "Manish Verma Classes", "dev": "MVS FOUNDATION",
                 "rating": "4.6", "reviews": "1.53K", "downloads": "50K+",
                 "icon": None, "live": False}


@router.get("/app-info")
def mvc_app_info(current_user=Depends(get_student)):
    now = _time.time()
    if _APP_INFO_CACHE["data"] and now - _APP_INFO_CACHE["at"] < 43200:
        return _APP_INFO_CACHE["data"]
    data = dict(_APP_FALLBACK)
    try:
        import httpx
        r = httpx.get(f"https://play.google.com/store/apps/details?id={_APP_PKG}&hl=en",
                      timeout=12, follow_redirects=True,
                      headers={"User-Agent": "Mozilla/5.0"})
        if r.status_code == 200:
            h = r.text
            m = _re.search(r'Rated ([0-9.]+) stars', h)
            if m:
                data["rating"] = m.group(1)
                data["live"] = True
            m = _re.search(r'([\d.,]+[KMB]?)\s*reviews', h)
            if m:
                data["reviews"] = m.group(1)
            m = _re.search(r'>([\d.,]+[KMB]\+)<[^>]*>(?:</div>)?\s*<div[^>]*>Downloads', h)
            if not m:
                m = _re.search(r'([\d.,]+[KMB]\+)(?=(?:(?!Downloads).){0,80}Downloads)', h, _re.S)
            if m:
                data["downloads"] = m.group(1)
            m = _re.search(r'property="og:image" content="([^"]+)"', h)
            if m:
                data["icon"] = m.group(1)
    except Exception:
        pass
    _APP_INFO_CACHE["at"] = now
    _APP_INFO_CACHE["data"] = data
    return data

# ==================================================================
#  APP REVIEW (moderated) — pehle admin approval, phir Play Store
# ==================================================================
@router.get("/app-review")
def my_app_review(db: Session = Depends(get_db), current_user=Depends(get_student)):
    from models import AppReview
    sp = get_student_profile(current_user, db)
    r = (db.query(AppReview).filter(AppReview.student_id == sp.id)
         .order_by(AppReview.id.desc()).first())
    if not r:
        return {"exists": False}
    return {"exists": True, "id": r.id, "rating": r.rating, "review": r.review or "",
            "status": r.status, "admin_note": r.admin_note or ""}


@router.post("/app-review")
def submit_app_review(payload: dict, db: Session = Depends(get_db), current_user=Depends(get_student)):
    from models import AppReview, User, UserRole, Notification
    sp = get_student_profile(current_user, db)
    try:
        rating = max(1, min(5, int(payload.get("rating") or 5)))
    except Exception:
        rating = 5
    review = (payload.get("review") or "").strip()
    if len(review) < 10:
        raise HTTPException(status_code=400, detail="Please write at least a short review (10+ characters).")
    if len(review) > 2000:
        review = review[:2000]
    db.add(AppReview(student_id=sp.id, rating=rating, review=review, status="posted"))
    for adm in db.query(User).filter(User.role == UserRole.admin).all():
        db.add(Notification(user_id=adm.id, title="New App Review",
                            message=f"{current_user.name} posted a {rating}\u2605 review on the Play Store.",
                            notif_type="app_review"))
    db.commit()
    return {"message": "Saved! Taking you to the Play Store now."}


# ---------------------------------------------------------------------------
# One-time self-heal migration: live MySQL me purani TEXT (64KB) columns ko
# LONGTEXT me badlo. create_all existing tables ALTER nahi karta, isliye ye
# startup pe chalta hai. SQLite ho to skip; table na ho to ignore (create_all
# naya schema bana dega). Idempotent — har boot pe safe.
def _migrate_dpp_bigtext():
    try:
        from database import SessionLocal as _SL
        from sqlalchemy import text as _sqltext
        db = _SL()
        try:
            if not (db.bind and db.bind.dialect.name == "mysql"):
                return
            for table, col in (("dpp_chunks", "data"),
                               ("dpp_answers", "answer_b64"),
                               ("dpp_packs", "q_pdf"),
                               ("dpp_packs", "s_pdf")):
                try:
                    db.execute(_sqltext(
                        "ALTER TABLE %s MODIFY COLUMN %s LONGTEXT" % (table, col)))
                    db.commit()
                except Exception:
                    db.rollback()
            # v51: allow_resubmit column (create_all purani tables ALTER nahi karta)
            try:
                db.execute(_sqltext(
                    "ALTER TABLE dpp_answers ADD COLUMN allow_resubmit TINYINT(1) NOT NULL DEFAULT 0"))
                db.commit()
            except Exception:
                db.rollback()
        finally:
            db.close()
    except Exception:
        pass


_migrate_dpp_bigtext()


# ============================= MVS SERVICES (student) =============================
def _service_practicals36(db, prof):
    """The list and its total use the same enrolment and current marks as Syllabus Tracker."""
    if not prof:
        return []
    import math
    from syllabus_routes import get_subject
    level, subjects, _ = _catalog28(db).enrolled(prof.subjects, prof.class_level, prof.class_name)
    rows = []
    for subject in subjects:
        marks = (get_subject(db, level, subject["code"]) or {}).get("marks") or {}
        if not marks.get("has_practical"):
            continue
        try:
            maximum = float(marks.get("practical_max") or 0)
        except (TypeError, ValueError, OverflowError):
            continue
        if math.isfinite(maximum) and maximum > 0:
            rows.append({"name": subject["name"], "code": subject["code"], "practical_max": maximum})
    return sorted(rows, key=lambda row: row["code"])


@router.get("/services")
def student_services(db: Session = Depends(get_db), current_user=Depends(get_student)):
    import mvs_services as MS
    from models import MVSService, MVSServiceInteraction as MI
    prof = get_student_profile(current_user, db)
    if not prof:
        return {"services": [], "has_practical": False}
    svcs = db.query(MVSService).filter(MVSService.active == True).order_by(  # noqa: E712
        MVSService.sort.asc(), MVSService.id.desc()).all()
    has_practical = bool(_service_practicals36(db, prof))
    visible = []
    for service in svcs:
        target = service
        if service.require_practical or service.kind == "practical":
            if not has_practical:
                continue
            # The legacy helper's second practical test uses exact names and base marks.
            # Apply its original active, class, session and batch checks only.
            from types import SimpleNamespace
            target = SimpleNamespace(active=service.active, target_class=service.target_class,
                                     target_session=service.target_session, target_batches=service.target_batches)
        if MS.service_visible_to(target, prof, db):
            visible.append(service)
    my = {}
    try:
        for r in db.query(MI).filter(MI.student_id == prof.id).all():
            my[r.service_id] = r
    except Exception:
        my = {}
    # Chat threads (service-wise) — card par chat button + unread badge ke liye
    chat_by_sid = {}
    try:
        from service_chat_models import ServiceChatThread, ServiceChatMsg
        # Purane paid students (feature se pehle buy kiya) ke liye bhi thread ensure karo,
        # taaki unke card par bhi chat button dikhe.
        have = {t.service_id for t in db.query(ServiceChatThread.service_id).filter(
            ServiceChatThread.student_id == prof.id).all()}
        made = False
        for sid_k, r in my.items():
            if (r.response == "yes") and (sid_k not in have):
                svc = next((x for x in visible if x.id == sid_k), None)
                db.add(ServiceChatThread(
                    service_id=sid_k, student_id=prof.id,
                    student_user_id=getattr(current_user, "id", None),
                    student_name=(getattr(current_user, "name", "") or "Student"),
                    student_phone=(getattr(prof, "phone", "") or ""),
                    student_class=(getattr(prof, "class_name", "") or getattr(prof, "class_level", "") or ""),
                    service_title=(svc.title if svc else ""), enabled=True))
                have.add(sid_k)
                made = True
        if made:
            db.commit()
        for t in db.query(ServiceChatThread).filter(ServiceChatThread.student_id == prof.id).all():
            unread = db.query(ServiceChatMsg).filter(
                ServiceChatMsg.thread_id == t.id,
                ServiceChatMsg.sender_role == "admin",
                ServiceChatMsg.id > (t.student_last_read_id or 0)).count()
            chat_by_sid[t.service_id] = {"enabled": bool(t.enabled), "unread": unread, "thread_id": t.id}
    except Exception:
        chat_by_sid = {}
    out = []
    for s in visible:
        r = my.get(s.id)
        out.append({
            "id": s.id, "kind": s.kind or "link", "title": s.title or "",
            "description": s.description or "", "thumbnail": s.thumbnail or "",
            "link": s.link or "", "price": s.price or "", "old_price": s.old_price or "",
            "tag": s.tag or "",
            "my_clicked": bool(r and r.clicked_at),
            "my_response": (r.response if r else ""),
            "chat": chat_by_sid.get(s.id),
        })
    return {"services": out, "has_practical": has_practical}


@router.get("/services/practical-subjects")
def student_practical_subjects(db: Session = Depends(get_db), current_user=Depends(get_student)):
    ps = _service_practicals36(db, get_student_profile(current_user, db))
    return {"subjects": ps, "count": len(ps),
            "total_marks": round(sum(p["practical_max"] for p in ps), 6)}


def _svc_interaction(db, prof, sid, user=None):
    from models import MVSServiceInteraction as MI
    nm = (getattr(user, "name", "") or getattr(prof, "name", "") or "")
    ph = (getattr(prof, "phone", "") or "")
    cls = (getattr(prof, "class_name", "") or getattr(prof, "class_level", "") or "")
    r = db.query(MI).filter(MI.service_id == sid, MI.student_id == prof.id).first()
    if not r:
        r = MI(service_id=sid, student_id=prof.id, student_name=nm, student_phone=ph, student_class=cls)
        db.add(r)
    else:
        if nm:
            r.student_name = nm
        if ph:
            r.student_phone = ph
        if cls:
            r.student_class = cls
    return r


@router.post("/services/{sid}/click")
def student_service_click(sid: int, db: Session = Depends(get_db), current_user=Depends(get_student)):
    from datetime import datetime as _dt
    from models import MVSService
    prof = get_student_profile(current_user, db)
    s = db.query(MVSService).filter(MVSService.id == sid, MVSService.active == True).first()  # noqa: E712
    if not s or not prof:
        raise HTTPException(404, "Service not found")
    r = _svc_interaction(db, prof, sid, current_user)
    if not r.clicked_at:
        r.clicked_at = _dt.utcnow()
    db.commit()
    return {"ok": True, "link": s.link or ""}


@router.post("/services/{sid}/purchase")
def student_service_purchase(sid: int, payload: dict = Body(...), db: Session = Depends(get_db),
                             current_user=Depends(get_student)):
    from datetime import datetime as _dt
    import scholarship as SCH
    from models import MVSService
    prof = get_student_profile(current_user, db)
    s = db.query(MVSService).filter(MVSService.id == sid).first()
    if not s or not prof:
        raise HTTPException(404, "Service not found")
    resp = str(payload.get("response") or "").strip().lower()
    if resp not in ("yes", "no"):
        raise HTTPException(400, "response must be yes/no")
    r = _svc_interaction(db, prof, sid, current_user)
    r.response = resp
    r.responded_at = _dt.utcnow()
    if resp == "yes":
        try:
            amt = payload.get("amount")
            r.amount = float(amt) if amt not in (None, "") else r.amount
        except Exception:
            pass
        shot = payload.get("screenshot") or ""
        if shot:
            # data-URL (already base64 from client) ya raw base64 — compress agar possible
            try:
                if shot.startswith("data:"):
                    import base64 as _b64
                    head, b64 = shot.split(",", 1)
                    raw = _b64.b64decode(b64)
                    r.screenshot = SCH.compress_banner(raw, max_w=1100) or shot
                else:
                    r.screenshot = shot[:4000000]
            except Exception:
                r.screenshot = shot[:4000000]
    else:
        r.amount = None
        r.screenshot = None
    # Purchase par chat auto-enable (admin approval ki zaroorat nahi)
    if resp == "yes":
        try:
            import service_chat_routes as SCC
            SCC.ensure_thread_on_purchase(db, sid, prof, current_user)
        except Exception:
            pass
    db.commit()
    return {"ok": True, "chat": (resp == "yes")}


@router.get("/events/active")
def student_events_active(db: Session = Depends(get_db), current_user=Depends(get_student)):
    """Student dashboard ka full-width countdown banner — active events (class-filtered).
    Soonest-upcoming pehle; countdown + thumbnail client-side."""
    from models import LiveEvent
    prof = get_student_profile(current_user, db)
    cl = str(getattr(prof, "class_level", "") or "").strip()
    # student ke saare batch ids (primary + active + add-on enrollments), siblings-expanded
    my_bids = set()
    for v in (getattr(prof, "active_batch_id", None), getattr(prof, "batch_id", None)):
        if v:
            my_bids.add(v)
    try:
        from models import StudentBatch as _SB
        for (bid,) in db.query(_SB.batch_id).filter(_SB.student_id == prof.id).all():
            if bid:
                my_bids.add(bid)
    except Exception:
        pass
    try:
        if my_bids:
            my_bids = set(_sibling_batch_ids(db, list(my_bids)))
    except Exception:
        pass
    out = []
    try:
        evs = db.query(LiveEvent).filter(LiveEvent.active == True).all()  # noqa: E712
    except Exception:
        evs = []
    for e in evs:
        tc = (e.target_class or "").strip()
        if tc and tc != cl:
            continue
        tb = getattr(e, "target_batch_id", None)
        if tb:
            try:
                tb_set = set(_sibling_batch_ids(db, [tb]))
            except Exception:
                tb_set = {tb}
            if not (my_bids & tb_set):
                continue
        out.append({"id": e.id, "title": e.title or "", "subtitle": e.subtitle or "",
                    "url": e.url or "", "video_url": e.video_url or "", "start_at": e.start_at or ""})
    # soonest start_at first (empty start_at last)
    out.sort(key=lambda x: (x["start_at"] == "", x["start_at"]))
    return {"events": out}


@router.post("/events/{eid}/click")
def student_event_click(eid: int, db: Session = Depends(get_db), current_user=Depends(get_student)):
    """Student ne event ka 'Join Now' dabaya — admin tracker ke liye record (ek student = ek row)."""
    from datetime import datetime as _dt
    from models import LiveEvent, LiveEventClick
    ev = db.query(LiveEvent).get(eid)
    if not ev:
        return {"ok": True}
    prof = get_student_profile(current_user, db)
    try:
        r = db.query(LiveEventClick).filter(LiveEventClick.event_id == eid,
                                            LiveEventClick.student_id == prof.id).first()
        if not r:
            r = LiveEventClick(event_id=eid, student_id=prof.id,
                               student_name=getattr(current_user, "name", "") or "",
                               student_phone=(getattr(prof, "phone", "") or ""),
                               student_class=str(getattr(prof, "class_level", "") or ""))
            db.add(r)
        r.clicked_at = _dt.utcnow()
        db.commit()
    except Exception:
        db.rollback()
    return {"ok": True}


# ---------------------------------------------------------------------------
# Social media links (admin-configurable; shown in the student "More" sheet)
# Reads the same AppSetting key/value rows the admin writes via /api/admin/social-links.
# ---------------------------------------------------------------------------
_SOCIAL_LINK_KEYS = ["youtube", "instagram", "telegram", "whatsapp", "facebook"]

@router.get("/social-links")
def student_social_links(db: Session = Depends(get_db), current_user=Depends(get_student)):
    from models import AppSetting
    out = {}
    for _k in _SOCIAL_LINK_KEYS:
        _row = db.query(AppSetting).filter(AppSetting.key == "social_" + _k).first()
        out[_k] = (_row.value if (_row and _row.value) else "")
    return out
