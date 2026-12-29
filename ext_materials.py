"""
EXTERNAL STUDY MATERIAL BRIDGE
==============================
Connects this CRM to the MVS Foundation Student Portal (Admin Console,
Backend V7.1) so that all study materials already uploaded there —
Notes, Question Bank, Syllabus, PYQs, TMA Solutions, Practical
Solutions, etc. — appear inside the Student & Teacher portals here
WITHOUT re-uploading anything.

How it works
------------
  CRM (this app)  --->  Student Portal  /api/integration/materials       (JSON list)
  CRM (this app)  --->  Student Portal  /api/integration/material/{id}/file  (file bytes)

Both calls are server-to-server with a shared secret key, so the key is
never exposed to browsers and no CORS setup is needed on either side.
The list is cached in memory for 5 minutes to keep things fast.

Railway environment variables (this CRM service)
------------------------------------------------
  STUDENT_PORTAL_URL = https://<student-portal-backend-domain>      (no trailing slash)
  STUDENT_PORTAL_KEY = <same secret that the Student Portal checks>

If these are not set, the endpoints respond with {"configured": false}
and the frontend shows a friendly "connection pending" card — nothing
breaks.
"""
import hashlib
import os
import re
import time
import threading
from collections import OrderedDict
from concurrent.futures import Future
from urllib.parse import quote

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response
from sqlalchemy.orm import Session

from database import get_db
from portal_assets import unchanged
from security import get_admin, get_current_user

router = APIRouter(prefix="/api/ext", tags=["External Study Material"])

CACHE_SECONDS = 300          # material list cache (5 min)
FILE_CACHE_SECONDS = 3600    # small per-file cache (1 hr)
FILE_CACHE_MAX = 20          # keep at most N files in memory
FILE_CACHE_BYTES = 32 * 1024 * 1024  # retained file bodies per worker

_list_cache = {"data": None, "ts": 0.0}
_file_cache = OrderedDict()
_file_flights = {}
_file_lock = threading.Lock()


def _cfg():
    url = (os.getenv("STUDENT_PORTAL_URL") or "").strip().rstrip("/")
    key = (os.getenv("STUDENT_PORTAL_KEY") or "").strip()
    return url, key


# MVS Portal medium alag-alag key/spelling se aa sakta hai — sab pakdo.
MEDIUM_KEYS = ["medium", "Medium", "MEDIUM", "language", "Language", "med",
               "medium_of_study", "study_medium", "medium_name", "mode_of_study",
               "lang", "student_medium", "medium_of_instruction", "instruction_medium",
               "medium_of_examination", "exam_medium", "course_medium", "mediumOfStudy",
               "medium_type", "study_language", "preferred_medium"]

def norm_medium(v):
    """Kisi bhi form ka medium -> 'Hindi' / 'English' / 'Both'. Pehchaan na ho to
    original trimmed value (khaali nahi karte). Blank -> ''."""
    t = str(v or "").strip()
    if not t:
        return ""
    low = t.lower()
    if low.startswith("eng") or low == "en" or low == "e":
        return "English"
    if low.startswith("hin") or low == "hi" or low == "h":
        return "Hindi"
    if "both" in low or "bilingual" in low or "dual" in low or low.startswith("bi"):
        return "Both"
    return t   # unknown label — waise ka waisa rakho (khoना nahi)

def pick_medium(st):
    """Raw portal student dict se medium nikalo (case-insensitive multi-key)."""
    if not isinstance(st, dict):
        return ""
    lower_map = {}
    for k in st.keys():
        try:
            lower_map.setdefault(str(k).lower(), k)
        except Exception:
            pass
    for k in MEDIUM_KEYS:
        v = st.get(k)
        if v and str(v).strip():
            return norm_medium(v)
        lk = lower_map.get(k.lower())
        if lk is not None:
            v = st.get(lk)
            if v and str(v).strip():
                return norm_medium(v)
    return ""


def _normalize(raw):
    """Accept slightly different field names from the Student Portal and
    normalize into the shape the frontend expects."""
    out = []
    for m in raw or []:
        if not isinstance(m, dict):
            continue
        link = m.get("link") or m.get("external_link") or m.get("url") or ""
        kind = m.get("kind") or ("link" if link and not m.get("has_file") else "file")
        cat = m.get("category") or m.get("tab") or m.get("section") or "Other"
        # PYQ safety-net: category ya title me PYQ/Previous Year ho to canonical karo
        _blob = (str(cat) + " " + str(m.get("title") or m.get("name") or "")).lower()
        if re.search(r"\bpyq\b|previous year|prev\.? year|past year|solved paper|old paper", _blob):
            if "pyq" not in _norm(cat) and "previousyear" not in _norm(cat):
                cat = "Solved PYQs"
        out.append({
            "id": str(m.get("id") or m.get("material_id") or ""),
            "title": m.get("title") or m.get("name") or "Untitled",
            "category": cat,
            "session": m.get("session") or m.get("batch") or m.get("stream") or "",
            "class_level": str(m.get("class_level") or m.get("class") or "") or None,
            "subject": m.get("subject") or "",
            "medium": m.get("medium") or "",
            "kind": kind,
            "link": link or None,
            "filename": m.get("filename") or "",
            "updated_at": m.get("updated_at") or m.get("created_at") or "",
        })
    # newest first if timestamps present
    out.sort(key=lambda x: x.get("updated_at") or "", reverse=True)
    return out


# ------------------------------------------------------------------
#  STUDENT-AWARE FILTERING
#  Batch decides session + class; medium & chosen subjects narrow it
#  further, exactly like the MVS Portal shows each student their own
#  materials. Teachers/admins see everything (they filter in the UI).
# ------------------------------------------------------------------
def _norm(t):
    return re.sub(r"[^a-z0-9]", "", (t or "").lower())


def _norm_cls(v):
    """Class level ko '10'/'12' par lao: '12th', 'Class 12', 'XII' sab '12'."""
    t = (v or "").strip().lower()
    if not t:
        return ""
    if t in ("xii", "x", "xi"):
        return {"xii": "12", "x": "10"}.get(t, "")
    m = re.search(r"(1[0-2]|[1-9])", t)
    return m.group(1) if m else ""


def _medium_ok(medium_mat, medium_stu):
    """'Both', 'Bilingual', 'Hindi/English', 'All', blank — sabko pass."""
    mm = (medium_mat or "").strip().lower()
    if not mm:
        return True
    if mm in ("both", "bilingual", "all", "hindi/english", "english/hindi",
              "hin/eng", "hindi & english", "english & hindi"):
        return True
    ms = (medium_stu or "").strip().lower()
    if not ms:
        return True
    return mm == ms


def _sess_bucket(session_text):
    """Classify a material's session into 'stream2' / 'syc'.
    MVS Portal par har material kisi ek session ka hota hai — blank session
    ko default (April/October/Stream 2) maana jata hai, warna woh dono
    tabs mein duplicate dikhta hai."""
    t = _norm(session_text)
    if "ondemand" in t or "syc" in t:
        return "syc"
    return "stream2"


def _batch_bucket(batch_name):
    """Student's batch -> (session_bucket, class_level)."""
    b = (batch_name or "").lower()
    if "safalta" in b:
        return "syc", "12"
    if "jeet" in b:
        return "syc", "10"
    if "udaan" in b or "aarambh" in b:
        return "stream2", "10"
    if "lakshya" in b or "manzil" in b:
        return "stream2", "12"
    return None, None


def _subject_match(mat_subject, student_subjects_norm):
    """Material subject vs student's chosen subjects (fuzzy, code-tolerant).
    Materials with no subject (syllabus, sample papers, etc.) show to all."""
    m = _norm(mat_subject)
    if not m:
        return True
    m_nodigits = re.sub(r"\d+", "", m)  # "dataentry336" -> "dataentry" (code stripped)
    for stu in student_subjects_norm:
        if not stu:
            continue
        stu_nd = re.sub(r"\d+", "", stu)
        for a in {m, m_nodigits}:
            for b in {stu, stu_nd}:
                if not a or not b:
                    continue
                if a == b:
                    return True
                shorter, longer = (a, b) if len(a) <= len(b) else (b, a)
                if len(shorter) >= 4 and shorter in longer:
                    return True
    return False


def _filter_for_student(mats, sp):
    sess, cls = _batch_bucket(getattr(sp, "batch_name", None) or
                              (getattr(sp, "batch", None).value if getattr(sp, "batch", None) else ""))
    if not cls:
        cls = getattr(sp, "class_level", None)
    cls = _norm_cls(cls) or cls
    medium = (getattr(sp, "medium", None) or "").lower()
    subs_norm = [_norm(x) for x in (getattr(sp, "subjects", None) or [])]

    out = []
    for m in mats:
        # session (bucket-based; blank = stream2 default)
        if sess and _sess_bucket(m.get("session")) != sess:
            continue
        # class ('12th' / 'Class 12' / 'XII' sab '12' ke barabar)
        mc = _norm_cls(m.get("class_level"))
        if cls and mc and mc != _norm_cls(cls):
            continue
        # medium ('Both' / bilingual / blank always passes)
        if medium and not _medium_ok(m.get("medium"), medium):
            continue
        # subject
        if subs_norm and not _subject_match(m.get("subject"), subs_norm):
            continue
        out.append(m)
    ctx = {"batch": getattr(sp, "batch_name", None) or "",
           "class_level": cls or "", "medium": getattr(sp, "medium", None) or "",
           "session_bucket": sess or ""}
    return out, ctx


def _filter_for_teacher(mats, tp):
    """Teachers see only the subjects (and classes) they teach.
    subject_classes: [{"subject":"Physics","class":"12"}, ...]"""
    sc = tp.subject_classes or []
    subs = [x.get("subject") for x in sc if isinstance(x, dict) and x.get("subject")]
    if not subs:
        subs = tp.subjects or []
    subs_norm = [_norm(x) for x in subs]
    if not subs_norm:          # profile incomplete -> show nothing extra, not everything
        return [], {"subjects": []}
    # NOTE: teachers multiple batches me padhate hain — isliye session/batch par
    # filter NAHI hota. Frontend ke session tabs se woh batch-wise dekh lete hain.
    # per-subject allowed classes (agar available hon)
    cls_map = {}
    for x in sc:
        if isinstance(x, dict) and x.get("subject"):
            cls_map.setdefault(_norm(x["subject"]), set()).add(str(x.get("class") or ""))

    out = []
    for m in mats:
        msub = m.get("subject") or ""
        if msub and not _subject_match(msub, subs_norm):
            continue
        if not msub:
            # general items (syllabus/sample papers without subject) sabko dikhao
            out.append(m)
            continue
        # class check: material ki class teacher ki us subject ki classes me honi chahiye
        mc = _norm_cls(m.get("class_level"))
        if mc:
            allowed = set()
            for sn, classes in cls_map.items():
                a, b = (sn, _norm(msub)) if len(sn) <= len(_norm(msub)) else (_norm(msub), sn)
                if sn == _norm(msub) or (len(a) >= 4 and a in b):
                    allowed |= {c for c in classes if c}
            if allowed and mc not in {_norm_cls(c) for c in allowed}:
                continue
        out.append(m)
    return out, {"subjects": subs}


_refreshing = {"on": False}


def _do_fetch():
    """Blocking external fetch (Student Portal) -> normalize -> cache mein daalo."""
    url, key = _cfg()
    r = httpx.get(url + "/api/integration/materials",
                  headers={"X-MVS-KEY": key}, timeout=30)
    r.raise_for_status()
    data = r.json()
    raw = data.get("materials") if isinstance(data, dict) else data
    mats = _normalize(raw)
    _list_cache["data"] = mats
    _list_cache["ts"] = time.time()
    return mats


def _bg_refresh():
    try:
        _do_fetch()
    except Exception:
        pass   # stale data chalta rahega; agli baar phir try
    finally:
        _refreshing["on"] = False


_teacher_refresh_lock = threading.Lock()
_teacher_failed_at = 0.0


def _teacher_material_sync():
    global _teacher_failed_at
    try:
        _do_fetch()
        _teacher_failed_at = 0.0
    except Exception:
        _teacher_failed_at = time.time()
    finally:
        with _teacher_refresh_lock:
            _refreshing["on"] = False


def _teacher_snapshot(force=False):
    """An empty cache must not block a Teacher request on the remote portal.
    Refresh once per worker. Cool down a failed cold read before retrying.
    """
    global _teacher_failed_at
    with _teacher_refresh_lock:
        now = time.time()
        mats = _list_cache["data"]
        stale = mats is None or now - _list_cache["ts"] >= CACHE_SECONDS
        failed = _teacher_failed_at > _list_cache["ts"] and now - _teacher_failed_at < 45
        if (force or stale) and not _refreshing["on"] and (force or not failed):
            _refreshing["on"] = True
            try:
                threading.Thread(target=_teacher_material_sync, daemon=True).start()
            except Exception:
                _refreshing["on"] = False
                _teacher_failed_at = now
                failed = True
        return mats, stale, _refreshing["on"], bool(failed and not _refreshing["on"])


def _fetch_list(refresh=False):
    """SWR: pehle ye endpoint cache stale hote hi external portal ko SYNCHRONOUSLY hit karta tha
    (httpx timeout 30s) -> har 5 min par kisi student ko 1.5-2.4s block jhelna padta tha. Ab stale
    hone par TURANT purana data do aur background thread me refresh karo -> student kabhi wait nahi
    karta. Sirf pehli-baar (cache bilkul khaali) ya explicit refresh par hi blocking fetch."""
    now = time.time()
    have = _list_cache["data"] is not None
    fresh = have and (now - _list_cache["ts"]) < CACHE_SECONDS
    if not refresh and fresh:
        return _list_cache["data"], True, False
    # stale + purana data maujood (aur explicit refresh nahi) -> instant stale + background refresh
    if have and not refresh:
        if not _refreshing["on"]:
            _refreshing["on"] = True
            try:
                threading.Thread(target=_bg_refresh, daemon=True).start()
            except Exception:
                _refreshing["on"] = False
        return _list_cache["data"], True, True
    # cache khaali (pehli baar) ya explicit refresh -> yahan blocking majboori hai
    try:
        mats = _do_fetch()
        return mats, False, False
    except Exception:
        if _list_cache["data"] is not None:
            return _list_cache["data"], True, True
        raise HTTPException(status_code=502, detail="Could not connect to MVS Portal") from None


def portal_get(path, timeout=20):
    """Server-to-server GET to the MVS Portal integration API. None on any failure."""
    url, key = _cfg()
    if not url or not key:
        return None
    try:
        r = httpx.get(url + path, headers={"X-MVS-KEY": key}, timeout=timeout)
        if r.status_code != 200:
            return None
        return r.json()
    except Exception:
        return None


def portal_probe_student(phone):
    """Diagnostic: (status, detail) — kyun student nahi mila."""
    url, key = _cfg()
    if not url or not key:
        return "not_configured", "STUDENT_PORTAL_URL / STUDENT_PORTAL_KEY Railway par set nahi hain."
    try:
        r = httpx.get(url + f"/api/integration/student?phone={phone}",
                      headers={"X-MVS-KEY": key}, timeout=20)
    except Exception:
        return "unreachable", "MVS Portal se connect nahi ho paya."
    if r.status_code == 404:
        return "endpoint_missing", "MVS Portal par /api/integration/student endpoint abhi bana hi nahi hai (404)."
    if r.status_code == 401:
        return "bad_key", "MVS Portal ne key reject kar di (401). STUDENT_PORTAL_KEY match nahi kar rahi."
    if r.status_code != 200:
        return "http_error", f"MVS Portal ne {r.status_code} return kiya."
    try:
        d = r.json()
    except Exception:
        return "bad_json", "MVS Portal ne valid JSON nahi bheja."
    if not d.get("found"):
        return "not_on_portal", "Is phone se koi student MVS Portal par nahi mila."
    if not _is_included(d):
        return "locked", "Is student ka Class Access 'Not Included' hai (MVS Portal par 'Included' hona chahiye)."
    return "ok", d


def _is_included(d):
    """MVS Portal ka 'Classes (Class Joining)' field: Included / Not Included.
    Boolean flag bhi accept karte hain (jo bhi format portal bheje)."""
    for k in ("class_joining", "class_access", "classes", "class_access_status"):
        v = d.get(k)
        if isinstance(v, str) and v.strip():
            t = _norm(v)                      # "not included" -> "notincluded"
            return t.startswith("included") or t == "yes" or t == "true"
        if isinstance(v, bool):
            return v
    v = d.get("class_access_unlocked")
    if isinstance(v, bool):
        return v
    if isinstance(v, str):
        t = _norm(v)
        return t.startswith("included") or t in ("yes", "true")
    return True   # field hi nahi bheja -> block mat karo


def portal_fetch_student(phone):
    """MVS Portal se ek student ki details (SSO onboarding ke liye)."""
    d = portal_get(f"/api/integration/student?phone={phone}")
    if not d or not d.get("found"):
        return None
    subs = []
    for x in (d.get("subjects") or []):
        nm = x.get("name") if isinstance(x, dict) else str(x)
        nm = (nm or "").split("(")[0].strip()
        if nm:
            subs.append(nm)
    def _pick(*keys):
        for k in keys:
            v = d.get(k)
            if v and str(v).strip():
                return str(v).strip()
        return ""
    out = dict(d)  # saare original keys bhi pass — unknown naam se bhi data na khoye
    out.update({
        "name": (d.get("name") or "").strip() or None,
        "phone": str(d.get("phone") or phone),
        "class_level": str(d.get("class_level") or d.get("class") or "") or None,
        "medium": pick_medium(d) or None,
        "session": (d.get("session") or "").strip(),
        "subjects": subs,
        "unlocked": _is_included(d),
        # exam info — class manager ke alag-alag naam se bhi accept karo
        "exam_session": _pick("exam_session", "examSession", "exam_session_label", "session"),
        "exam_stream": _pick("exam_stream", "examStream", "stream", "nios_stream"),
        "nios_ref": _pick("nios_ref", "nios_reference", "niosref", "reference",
                          "reference_no", "ref_no", "refno", "enrollment",
                          "enrollment_no", "enrollment_number", "enrolment_no",
                          "nios_enrollment", "roll_no", "registration_no",
                          "reg_no", "regno", "admission_no", "adm_no"),
    })
    return out


def portal_unlocked_students():
    """Sabhi unlocked (class-access) portal students — pending list ke liye."""
    d = portal_get("/api/integration/unlocked-students", timeout=30)
    rows = d.get("students") if isinstance(d, dict) else d
    return rows if isinstance(rows, list) else None


@router.get("/materials")
def ext_materials(refresh: int = 0, db: Session = Depends(get_db),
                  current_user=Depends(get_current_user), teacher_async: bool = False):
    """Study materials from the Student Portal.
    Students get a personalised list (batch/session + class + medium + subjects);
    teachers get their assigned subjects and admins get everything."""
    url, key = _cfg()
    if not url or not key:
        return {"configured": False, "materials": []}

    role = getattr(current_user.role, "value", str(current_user.role))
    if role == "teacher":
        from models import TeacherProfile
        tp = db.query(TeacherProfile.subjects, TeacherProfile.subject_classes).filter(
            TeacherProfile.user_id == current_user.id).first()
        if not tp:
            raise HTTPException(status_code=404, detail="Teacher profile not found")
    elif role == "student":
        from models import StudentProfile
        sp = db.query(StudentProfile.batch_name, StudentProfile.batch, StudentProfile.class_level,
                      StudentProfile.medium, StudentProfile.subjects).filter(
            StudentProfile.user_id == current_user.id).first()
        if not sp:
            raise HTTPException(status_code=404, detail="Student profile not found")

    db.close()  # retain only the filter fields during external I/O
    if role == "teacher" and teacher_async:
        mats, stale, pending, failed = _teacher_snapshot(force=bool(refresh))
        filtered, ctx = _filter_for_teacher(mats or [], tp)
        return {"configured": True, "cached": mats is not None, "stale": stale,
                "role": "teacher", "ctx": ctx, "materials": filtered,
                "pending": pending, "sync_failed": failed}

    mats, cached, stale = _fetch_list(refresh=bool(refresh))
    result = {"configured": True, "cached": cached, "stale": stale, "role": role}
    if role == "student":
        mats, result["ctx"] = _filter_for_student(mats, sp)
    elif role == "teacher":
        mats, result["ctx"] = _filter_for_teacher(mats, tp)
    result["materials"] = mats
    return result


def _fetch_file(mid, url, key, filename):
    """Fetch with the shared integration key. A redirected CDN receives no key."""
    origin = httpx.URL(url)

    def restrict_key(request):
        dest = request.url
        if (dest.scheme, dest.host, dest.port) != (origin.scheme, origin.host, origin.port):
            request.headers.pop("X-MVS-KEY", None)

    with httpx.Client(timeout=120, follow_redirects=True,
                      event_hooks={"request": [restrict_key]}) as client:
        response = client.get(f"{url}/api/integration/material/{quote(mid, safe='')}/file",
                              headers={"X-MVS-KEY": key})
        response.raise_for_status()
    data = response.content
    disp = response.headers.get("content-disposition")
    if not disp or not disp.isascii() or "://" in disp or key in disp:
        disp = f'inline; filename="{filename}"'
    ctype = response.headers.get("content-type") or "application/pdf"
    if not ctype.isascii() or "://" in ctype or key in ctype:
        ctype = "application/pdf"
    return {"bytes": data, "disp": disp, "ctype": ctype, "ts": time.monotonic(),
            "etag": 'W/"' + hashlib.sha256(data).hexdigest() + '"'}


def _cached_file(mid, url, key, filename):
    # Only the fixed integration's shared library belongs here. Never store
    # browser credentials, personalized files or an upstream response object.
    with _file_lock:
        now = time.monotonic()
        for old_id in list(_file_cache):
            if now - _file_cache[old_id]["ts"] >= FILE_CACHE_SECONDS:
                del _file_cache[old_id]
        if mid in _file_cache:
            _file_cache.move_to_end(mid)
            return _file_cache[mid]
        flight = _file_flights.get(mid)
        owner = flight is None
        if owner:
            flight = _file_flights[mid] = Future()

    # Concurrent opens of the same material share one fetch, even if too
    # large to retain. Other IDs proceed without waiting for this download.
    if not owner:
        try:
            return flight.result(timeout=120)
        except TimeoutError:
            return None

    entry = None
    try:
        entry = _fetch_file(mid, url, key, filename)
        size = len(entry["bytes"])
        if size <= FILE_CACHE_BYTES and FILE_CACHE_MAX > 0:
            with _file_lock:
                total = sum(len(c["bytes"]) for c in _file_cache.values())
                while len(_file_cache) >= FILE_CACHE_MAX or total + size > FILE_CACHE_BYTES:
                    _, evicted = _file_cache.popitem(last=False)
                    total -= len(evicted["bytes"])
                _file_cache[mid] = entry
    except Exception:
        # Never expose the portal URL, signed CDN URL or integration key.
        entry = None
    finally:
        with _file_lock:
            _file_flights.pop(mid, None)
            flight.set_result(entry)
    return entry


@router.get("/material/{mid}/file")
def ext_material_file(mid: str, request: Request, dl: int = 0,
                      current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    """Authorize even conditional requests. dl=1 forces download."""
    db.close()  # no connection held across cache waits or upstream I/O
    url, key = _cfg()
    if not url or not key:
        raise HTTPException(status_code=503, detail="MVS Portal connection is not configured")
    filename = "material_" + re.sub(r"[^a-zA-Z0-9_.-]", "_", mid) + ".pdf"
    entry = _cached_file(mid, url, key, filename)
    if entry is None:
        raise HTTPException(status_code=502, detail="File fetch failed")
    headers = {"Cache-Control": "private, no-cache, must-revalidate",
               "Vary": "Authorization, Cookie, Accept-Encoding", "ETag": entry["etag"]}
    if unchanged(request, entry["etag"]):
        return Response(status_code=304, headers=headers)
    headers["Content-Disposition"] = f'attachment; filename="{filename}"' if dl else entry["disp"]
    return Response(content=entry["bytes"], media_type=entry["ctype"], headers=headers)



@router.get("/student-check")
def ext_student_check(phone: str, current_user=Depends(get_admin), db: Session = Depends(get_db)):
    """Admin debug: is phone ke liye MVS Portal se kya response aa raha hai."""
    db.close()
    ph = "".join(ch for ch in str(phone) if ch.isdigit())[-10:]
    status, detail = portal_probe_student(ph)
    return {"phone": ph, "status": status,
            "detail": detail if isinstance(detail, str) else "Student mil gaya",
            "data": detail if not isinstance(detail, str) else None}


@router.get("/status")
def ext_status(current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    """Quick connection health check (used for debugging)."""
    db.close()
    url, key = _cfg()
    if not url or not key:
        return {"configured": False}
    try:
        r = httpx.get(url + "/api/integration/materials",
                      headers={"X-MVS-KEY": key}, timeout=15)
        ok = r.status_code == 200
        n = 0
        cats, sess_seen = {}, {}
        if ok:
            d = r.json()
            raw = d.get("materials", []) if isinstance(d, dict) else d
            n = len(raw)
            for m in _normalize(raw):
                c = m.get("category") or "Other"
                cats[c] = cats.get(c, 0) + 1
                sv = m.get("session") or "(blank)"
                sess_seen[sv] = sess_seen.get(sv, 0) + 1
        return {"configured": True, "reachable": ok, "status_code": r.status_code,
                "count": n, "categories": cats, "sessions": sess_seen}
    except Exception:
        return {"configured": True, "reachable": False, "error": "MVS Portal unavailable"}
