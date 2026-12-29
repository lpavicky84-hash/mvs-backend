"""
Web Push sender (VAPID) — ab EVERY notification ke saath phone push jaata hai.

Architecture: ek persistent background worker + queue. notify() sirf enqueue karta
hai (micro-seconds, request block nahi hoti). Worker short window me saare jobs
drain karke payload-wise COALESCE karta hai — isliye 9798-student broadcast bhi
1 DB query + N sends ban jaata hai (thread/session explosion nahi).

VAPID keys env me na ho to sab gracefully no-op.
  VAPID_PUBLIC_KEY, VAPID_PRIVATE_KEY, VAPID_SUBJECT
"""
import os
import json
import time
import hashlib
import threading
import logging
import re as _re_px

# Push notification title/body ko bhi emoji-free rakho (★ ₹ Hindi preserve).
_PX_EMOJI_RE = _re_px.compile(
    "[\U0001F300-\U0001FAFF\U0001F000-\U0001F0FF\U00002600-\U00002604"
    "\U00002607-\U000026FF\U00002700-\U000027BF\U0001F1E6-\U0001F1FF"
    "\U00002B00-\U00002BFF\U0000FE00-\U0000FE0F\U0000200D\U000020E3\U00002139]",
    _re_px.UNICODE)


def _px_clean(s):
    if not s:
        return s
    try:
        t = _PX_EMOJI_RE.sub("", str(s))
        t = _re_px.sub(r"[ \t]{2,}", " ", t)
        return t.strip()
    except Exception:
        return s

try:
    import queue as _queue
except Exception:
    _queue = None

_PUB = (os.getenv("VAPID_PUBLIC_KEY") or "").strip()
_PRIV = (os.getenv("VAPID_PRIVATE_KEY") or "").strip()
_SUBJ = (os.getenv("VAPID_SUBJECT") or "mailto:support@mvsfoundation.in").strip()

_Q = _queue.Queue(maxsize=200000) if _queue else None
_worker_lock = threading.Lock()
_worker_started = False

# Teacher broadcasts are already coalesced at commit. Keep them independent of
# the normal queue's debounce and pending task, chat and reminder jobs.
_NOTICE_Q = _queue.Queue(maxsize=64) if _queue else None
_notice_lock = threading.Lock()
_notice_thread = None
_logger = logging.getLogger(__name__)

# ===== DEDUP: ek hi notification (same user + same title/body/url) ko baar-baar push na karo.
# Bug tha: task-sync/retry ki wajah se purana notification phone par repeat ho raha tha.
# Window ke andar same payload dobara aaye to us user ke liye skip. =====
_RECENT = {}
_RECENT_LOCK = threading.Lock()
_RECENT_TTL = 12 * 3600          # 12 ghante: same content dobara push nahi
_RECENT_MAX = 120000


def _dedup_filter(ids, pj):
    """Return sirf un user_ids ko jinhe ye EXACT payload pichle _RECENT_TTL me nahi gaya."""
    now = time.time()
    h = hashlib.md5(pj.encode("utf-8")).hexdigest()
    out = []
    try:
        with _RECENT_LOCK:
            if len(_RECENT) > _RECENT_MAX:
                for k, t in list(_RECENT.items()):
                    if now - t > _RECENT_TTL:
                        _RECENT.pop(k, None)
            for uid in ids:
                key = str(uid) + "|" + h
                if now - _RECENT.get(key, 0) > _RECENT_TTL:
                    _RECENT[key] = now
                    out.append(uid)
    except Exception:
        return ids
    return out


def enabled():
    return bool(_PUB and _PRIV and _Q is not None)


def public_key():
    return _PUB


def _ids(user_ids):
    seq = user_ids if isinstance(user_ids, (list, tuple, set)) else [user_ids]
    out = []
    for u in seq:
        try:
            if u:
                out.append(int(u))
        except Exception:
            pass
    return out


# ===== Role -> portal path mapping (har notification SAHI app me khule) =====
# Bug tha: har push ka url "/" (root) jaata tha -> root student Class Manager login hai,
# isliye teacher/editor/etc ke notification click karte hi STUDENT app khul jaata tha. Ab
# recipient ke role se portal nikaalke payload me `portal` (+ scoped url) bhejte hain, aur
# service worker us portal ki hi window focus/open karta hai.
_ROLE_PORTAL = {
    "admin": "admin", "teacher": "teacher", "student": "student",
    "production_manager": "production", "editor": "editor",
    "youtuber": "youtuber", "graphics": "graphics",
}


def portal_for_role(role):
    r = getattr(role, "value", role)
    return _ROLE_PORTAL.get(str(r or "").strip(), "")


def portal_for_user(db, user_id):
    """Recipient user ka portal (teacher/student/editor/...) uske role se. Fail -> ''."""
    try:
        from models import User
        row = db.query(User.role).filter(User.id == int(user_id)).first()
        return portal_for_role(row[0]) if row else ""
    except Exception:
        return ""


def deeplink_url(portal, notif_type, ref=None):
    """Notification tap -> SAHI section ka URL. IMPORTANT: student portal sirf ROOT '/' par serve
    hoti hai (koi '/student' route nahi -> warna 404 'Not Found' aata tha). Baaki sab portals ke
    apne path hain (/teacher, /admin, /editor, ...). Query ?nt=<type>&nr=<ref> frontend deep-link ke liye."""
    p = (portal or "").strip()
    base = "" if p == "student" else p          # student -> root; baaki -> /<portal>
    path = ("/" + base) if base else "/"
    if p and notif_type:
        q = "nt=" + str(notif_type)
        if ref not in (None, ""):
            q += "&nr=" + str(ref)
        path = path + ("&" if "?" in path else "?") + q
    return path


def enqueue(user_ids, title, body, url="/", tag=None, portal=""):
    """Notification ke saath phone push queue me daalo (best-effort, non-blocking)."""
    if not enabled():
        return
    ids = _ids(user_ids)
    if not ids:
        return
    payload = {"title": (_px_clean(str(title or "MVS Foundation")) or "MVS Foundation")[:160],
               "body": (_px_clean(str(body or "")) or "")[:480], "url": url or "/"}
    if portal:
        payload["portal"] = str(portal)[:20]
    if tag:
        payload["tag"] = str(tag)[:80]
    pj = json.dumps(payload, sort_keys=True)
    ids = _dedup_filter(ids, pj)          # same notification dobara push na ho
    if not ids:
        return
    try:
        _Q.put_nowait((ids, pj))
        _ensure_worker()
    except Exception:
        pass


# backward-compatible helpers
def push_many(user_ids, title, body, url="/", tag=None):
    enqueue(user_ids, title, body, url=url, tag=tag)


def push_one(user_id, title, body, url="/", tag=None):
    if user_id:
        enqueue([user_id], title, body, url=url, tag=tag)


def _ensure_worker():
    global _worker_started
    if _worker_started or not enabled():
        return
    with _worker_lock:
        if _worker_started:
            return
        try:
            threading.Thread(target=_worker_loop, daemon=True).start()
            _worker_started = True
        except Exception:
            pass


def _worker_loop():
    while True:
        try:
            first = _Q.get()
            batch = [first]
            deadline = time.time() + 0.5     # chhoti window me coalesce
            while len(batch) < 20000:
                rem = deadline - time.time()
                if rem <= 0:
                    break
                try:
                    batch.append(_Q.get(timeout=rem))
                except Exception:
                    break
            _process(batch)
        except Exception:
            time.sleep(1)


def enqueue_student_notice(recipients, title, message, batch):
    """One non-blocking job per committed inbox batch. Web Push is best effort."""
    global _notice_thread
    if not enabled() or not recipients or _NOTICE_Q is None:
        return False
    payload = json.dumps({
        "title": (_px_clean(title) or "MVS Foundation")[:160],
        "body": (_px_clean(message) or "")[:480],
        "url": deeplink_url("student", "teacher_message"),
        "portal": "student", "tag": "notice-" + batch,
    }, ensure_ascii=False, separators=(",", ":"))
    try:
        with _notice_lock:
            if _notice_thread is None or not _notice_thread.is_alive():
                _notice_thread = threading.Thread(target=_notice_loop, name="student-notices", daemon=True)
                _notice_thread.start()
        _NOTICE_Q.put_nowait((tuple(recipients), payload))
        return True
    except Exception:
        _logger.warning("Student push unavailable or queue full")
        return False


def _notice_loop():
    while True:
        ids, payload = _NOTICE_Q.get()
        try:
            _dispatch_notice(ids, payload)
        except Exception:
            _logger.warning("Student push dispatch failed for a saved notice")
        finally:
            _NOTICE_Q.task_done()
            del ids, payload


def _dispatch_notice(ids, payload):
    """Recheck active student roles. Release DB before the network work begins."""
    from database import SessionLocal
    from models import User
    from push_models import PushSubscription as P
    from sqlalchemy.exc import OperationalError

    for attempt in range(2):
        by_endpoint = {}
        try:
            with SessionLocal() as db:
                for i in range(0, len(ids), 800):
                    rows = db.query(P.id, P.endpoint, P.p256dh, P.auth).join(
                        User, P.user_id == User.id).filter(
                            P.user_id.in_(ids[i:i + 800]), User.is_active == True, User.role == "student")
                    for sub in rows:
                        prev = by_endpoint.get(sub.endpoint)
                        if sub.endpoint and (prev is None or sub.id > prev[0]):
                            by_endpoint[sub.endpoint] = tuple(sub)
            break
        except OperationalError:
            if attempt:
                raise
            time.sleep(0.25)
    if not by_endpoint:
        return
    dead = _send_group(list(by_endpoint.values()), payload, urgent=True)
    if dead:
        from sqlalchemy import tuple_
        expired = set(dead)
        # A device may have subscribed again while a request was in flight.
        stale = [(sid, url) for sid, url, _, _ in by_endpoint.values() if sid in expired]
        with SessionLocal() as db:
            for i in range(0, len(stale), 400):
                db.query(P).filter(tuple_(P.id, P.endpoint).in_(stale[i:i+400])).delete(
                    synchronize_session=False)
            db.commit()


def _role_portal(role):
    """UserRole -> jis app (portal) pe notification khulna chahiye."""
    r = (getattr(role, "value", None) or str(role or "")).strip().lower()
    if r == "production_manager":
        return "production"
    if r in ("teacher", "student", "admin", "editor", "graphics", "youtuber"):
        return r
    return ""


def _payload_with_portal(pj, portal):
    """Payload me recipient ka portal daalo aur url ko us app ke path par set karo. Isse SW ko
    pata chal jaata hai ki kaunsa app kholna hai -> teacher ka notification student app pe nahi
    khulega. Original deep-link (task id) ?n= me rakho (app chahe to use kare)."""
    if not portal:
        return pj
    try:
        import urllib.parse as _up
        d = json.loads(pj)
        link = d.get("url") or ""
        # STUDENT portal sirf ROOT '/' par serve hoti hai (koi '/student' route nahi hai ->
        # tap karne par backend '{"detail":"Not Found"}' 404 deta tha). Isliye student -> '/',
        # baaki portals -> '/<portal>'. (deeplink_url bhi yahi rule follow karta hai.)
        root = "/" if portal == "student" else ("/" + portal)
        if portal == "admin" and str(link).startswith(("/?nt=", "/admin?nt=")):
            d["url"] = "/admin?" + _up.urlsplit(link).query
        elif link and str(link) not in ("/", ""):
            sep = "&" if "?" in root else "?"
            d["url"] = root + sep + "n=" + _up.quote(str(link), safe="")
        else:
            d["url"] = root
        d["portal"] = portal
        return json.dumps(d, sort_keys=True)
    except Exception:
        return pj


def _process(batch):
    # payload-wise user_ids coalesce
    groups = {}
    for ids, pj in batch:
        s = groups.get(pj)
        if s is None:
            s = set(); groups[pj] = s
        s.update(ids)
    try:
        from database import SessionLocal
        from push_models import PushSubscription
    except Exception:
        return
    db = SessionLocal()
    try:
        for pj, uidset in groups.items():
            uids = list(uidset)
            # user_id -> portal (role-based): notification ko SAHI app pe kholne ke liye.
            role_map = {}
            try:
                from models import User
                for i in range(0, len(uids), 900):
                    for uid, role, enabled, access in db.query(
                            User.id, User.role, User.is_active, User.allowed_sections).filter(
                            User.id.in_(uids[i:i + 900])):
                        portal = _role_portal(role)
                        if not enabled:
                            continue
                        if portal == "admin" and access is not None:
                            from urllib.parse import parse_qs, urlsplit
                            from admin_routes import admin_alert_allowed
                            link = json.loads(pj).get("url") or ""
                            if not link.startswith(("/?nt=", "/admin?nt=")):
                                continue
                            kind = parse_qs(urlsplit(link).query).get("nt", [""])[0]
                            if not admin_alert_allowed(access, kind):
                                continue
                        role_map[uid] = portal
            except Exception:
                try: db.rollback()
                except Exception: pass
            # subscriptions ko PORTAL ke hisaab se group karo (har portal ka alag payload+url).
            by_portal = {}
            for i in range(0, len(uids), 900):
                chunk = uids[i:i + 900]
                try:
                    for s in db.query(PushSubscription).filter(
                            PushSubscription.user_id.in_(chunk)).all():
                        if s.user_id not in role_map:
                            continue
                        p = role_map[s.user_id]
                        by_portal.setdefault(p, []).append((s.id, s.endpoint, s.p256dh, s.auth))
                except Exception:
                    try: db.rollback()
                    except Exception: pass
            # This worker owns a read-only snapshot of plain tuples. Release
            # the SQL connection before the remote push calls and retries.
            db.rollback()
            for p, rows in by_portal.items():
                if not rows:
                    continue
                dead = _send_group(rows, _payload_with_portal(pj, p))
                for i in range(0, len(dead), 900):
                    try:
                        db.query(PushSubscription).filter(
                            PushSubscription.id.in_(dead[i:i + 900])).delete(synchronize_session=False)
                        db.commit()
                    except Exception:
                        try: db.rollback()
                        except Exception: pass
    finally:
        try:
            db.close()
        except Exception:
            pass


def _send_group(rows, payload_json, urgent=False):
    """rows = [(id, endpoint, p256dh, auth), ...] (plain tuples, thread-safe). Returns dead ids."""
    dead = []
    from concurrent.futures import ThreadPoolExecutor
    import requests
    local = threading.local()
    sessions = []

    def _run(r):
        try:
            if not hasattr(local, "session"):
                local.session = requests.Session()
                sessions.append(local.session)
            return r[0], _send_one(r[1], r[2], r[3], payload_json, local.session, urgent)
        except Exception:
            # A bad endpoint must not replay successful pushes to the rest of the class.
            return r[0], False

    try:
        with ThreadPoolExecutor(max_workers=24) as ex:
            for sid, res in ex.map(_run, rows):
                if res == "dead":
                    dead.append(sid)
    finally:
        for session in sessions:
            session.close()
    return dead


def _send_one(endpoint, p256dh, auth, payload_json, session=None, urgent=False):
    from pywebpush import webpush, WebPushException
    from requests.exceptions import ConnectTimeout
    for attempt in range(2):
        try:
            if session is not None:
                session.cookies.clear()
            webpush(
                subscription_info={"endpoint": endpoint, "keys": {"p256dh": p256dh, "auth": auth}},
                data=payload_json,
                vapid_private_key=_PRIV, vapid_claims={"sub": _SUBJ},
                ttl=86400, timeout=(3.05, 6), requests_session=session,
                headers={"Urgency": "high"} if urgent else {},
            )
            return True
        except WebPushException as exc:
            resp = getattr(exc, "response", None)
            code = getattr(resp, "status_code", None)
            if code in (404, 410):
                return "dead"
            if not urgent or attempt or code not in (429, 502, 503, 504):
                return False
            delay = (getattr(resp, "headers", {}) or {}).get("Retry-After", "1")
            if not str(delay).isdigit() or int(delay) > 3:
                return False
            time.sleep(int(delay))
        except ConnectTimeout:
            if not urgent or attempt:
                return False
            time.sleep(0.25)
        except Exception:
            # A read timeout can occur after acceptance. Do not send twice.
            return False
