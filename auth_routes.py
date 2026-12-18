from fastapi import APIRouter, Depends, HTTPException, status, Request, Response
from sqlalchemy.orm import Session
from datetime import datetime

from database import get_db
from security import hash_password, verify_password, create_access_token, get_current_user, issue_session_token, verify_dummy
from models import User, TeacherProfile, StudentProfile, UserRole
from schemas import RegisterRequest, LoginRequest, TokenResponse, UserOut
import ratelimit as _rl
import logging as _logging
import os as _os
import re as _re

_sec_log = _logging.getLogger("mvs.security")


def _admin_ip_check(request, ip, user_id):
    """Optional admin IP allowlist. Enforced ONLY if env ADMIN_IP_ALLOWLIST is set (comma-separated
    IPs or CIDRs). Empty/unset = no enforcement (default, zero lockout risk). Supports IPv4/IPv6/CIDR."""
    raw = (_os.getenv("ADMIN_IP_ALLOWLIST", "") or "").strip()
    if not raw:
        return
    import ipaddress
    try:
        ipobj = ipaddress.ip_address(ip)
    except Exception:
        _sec_log.warning("ADMIN_IP block (unparseable) ip=%s user=%s", ip, user_id)
        raise HTTPException(status_code=403, detail="Admin login sirf approved network se allowed hai.")
    for a in [x.strip() for x in raw.split(",") if x.strip()]:
        try:
            if "/" in a:
                if ipobj in ipaddress.ip_network(a, strict=False):
                    return
            elif ipobj == ipaddress.ip_address(a):
                return
        except Exception:
            continue
    _sec_log.warning("ADMIN_IP block ip=%s user=%s", ip, user_id)
    raise HTTPException(status_code=403, detail="Admin login sirf approved network se allowed hai. Owner se contact karein.")


_COMMON_PW = {"password", "password1", "admin123", "12345678", "123456789", "qwerty123",
              "mvsadmin", "mvsfoundation", "admin@123", "welcome1", "iloveyou", "letmein1"}


def validate_admin_password(pw):
    """Strength policy for ADMIN passwords only (students/teachers unaffected). Raises 400 if weak."""
    pw = pw or ""
    if len(pw) < 10:
        raise HTTPException(status_code=400, detail="Admin password kam se kam 10 characters ka hona chahiye.")
    if not _re.search(r"[A-Za-z]", pw) or not _re.search(r"\d", pw):
        raise HTTPException(status_code=400, detail="Admin password me letters aur numbers dono hone chahiye.")
    if pw.lower() in _COMMON_PW:
        raise HTTPException(status_code=400, detail="Ye password bahut common/guessable hai — kuch strong chuno.")


def _login_guard(request, username):
    """Brute-force gate used by every credential endpoint. Raises 429 while locked."""
    ip = _rl.client_ip(request)
    wait = _rl.locked_for(ip=ip, username=username)
    if wait > 0:
        _sec_log.warning("LOGIN_LOCKED ip=%s user=%s retry_in=%ss", ip, username, wait)
        raise HTTPException(status_code=429,
                            detail="Bahut zyada galat attempts. %d minute baad dobara try karein." % max(1, round(wait / 60)))
    return ip


def _login_failed(request, ip, username):
    """Record a failed attempt + audit log. Returns nothing (caller raises 401)."""
    locked = _rl.record_failure(ip=ip, username=username)
    _sec_log.warning("LOGIN_FAIL ip=%s user=%s%s", ip, username, (" LOCKED %ss" % locked) if locked else "")


router = APIRouter(prefix="/api/auth", tags=["Auth"])

# ---- Persistent auth cookie (iOS "Add to Home Screen" PWA bulletproof) ----
# Login par localStorage ke saath-saath server ek long-lived httpOnly cookie bhi set karta hai.
# iOS standalone PWA par localStorage kabhi relaunch pe kho jaata hai -> is cookie se session
# recover ho jaata hai (bina dobara login kiye). Cookie SERVER-set hai isliye iOS ITP ke JS-cookie
# 7-din cap se bhi bachi rehti hai. Same-origin (app.mvsfoundation.in khud API serve karta hai)
# isliye SameSite=Lax kaafi hai.
AUTH_COOKIE = "mvs_auth"

def _auth_cookie_max_age():
    try:
        from security import ACCESS_TOKEN_EXPIRE_HOURS as _H
        return int(_H) * 3600
    except Exception:
        return 720 * 3600

def _set_auth_cookie(response, tok):
    try:
        response.set_cookie(key=AUTH_COOKIE, value=tok, max_age=_auth_cookie_max_age(),
                            httponly=True, samesite="lax", secure=True, path="/")
    except Exception:
        pass

def _clear_auth_cookie(response):
    try:
        response.delete_cookie(key=AUTH_COOKIE, path="/")
    except Exception:
        pass

def _token_from_request(request):
    """header Bearer -> ?t=/?token= -> cookie se token nikaalo."""
    try:
        auth = request.headers.get("authorization") or ""
        if auth.lower().startswith("bearer "):
            t = auth[7:].strip()
            if t:
                return t
    except Exception:
        pass
    try:
        t = request.query_params.get("t") or request.query_params.get("token")
        if t:
            return t
    except Exception:
        pass
    try:
        return request.cookies.get(AUTH_COOKIE)
    except Exception:
        return None


@router.api_route("/session", methods=["GET", "POST"])
def auth_session(request: Request, response: Response, db: Session = Depends(get_db)):
    """iOS PWA session-recovery + cookie-refresh.
    - Token header/query/cookie me se kahin se bhi lo, validate karo.
    - Student single-session rule (2 slot) yahan bhi enforce (doosre device wala kick bana rahe).
    - Persistent cookie refresh karo aur token wapas do -> frontend bina login kiye session restore kare.
    localStorage ho ya na ho, dono case me kaam karta hai."""
    import json as _json
    from security import decode_token, _role_val, SESSION_SUPERSEDED
    tok = _token_from_request(request)
    if not tok:
        raise HTTPException(status_code=401, detail="Not authenticated")
    payload = decode_token(tok)   # invalid/expire -> 401
    uid = payload.get("sub")
    if not uid:
        raise HTTPException(status_code=401, detail="Invalid token")
    user = db.query(User).filter(User.id == int(uid)).first()
    if not user or not user.is_active:
        raise HTTPException(status_code=401, detail="User not found or inactive")
    # A refresh must respect the same logout-all version as get_current_user.
    # Never re-issue an old session with the user's new version.
    if str(payload.get("tv", 0) or 0) != str(user.token_version or 0):
        from fastapi.responses import JSONResponse
        expired = JSONResponse(status_code=401, content={"detail": "SESSION_REVOKED"})
        _clear_auth_cookie(expired)
        return expired
    response.headers["Cache-Control"] = "private, no-store"
    if _role_val(user) == "student":
        tsid = payload.get("sid")
        if tsid:
            raw = getattr(user, "active_sessions", None)
            if raw:
                try:
                    slots = _json.loads(raw) or {}
                except Exception:
                    slots = {}
                valid = set(v for v in slots.values() if v)
                if valid and tsid not in valid:
                    # Superseded (doosre device ne kick kiya): COOKIE bhi clear karo taaki ye dead
                    # session dobara recover na ho. (raise HTTPException response ka cookie discard
                    # kar deta hai, isliye JSONResponse + delete_cookie se return karte hain.)
                    from fastapi.responses import JSONResponse as _JR
                    _resp = _JR(status_code=401, content={"detail": SESSION_SUPERSEDED})
                    try:
                        _resp.delete_cookie(key=AUTH_COOKIE, path="/")
                    except Exception:
                        pass
                    return _resp
    # SLIDING SESSION: har app-load/refresh par FRESH token (wahi sid -> student device-kick nahi,
    # slot match rehta) + cookie refresh. Isse active user ki session practically kabhi expire nahi
    # hoti -> sirf explicit logout par band. Fresh na ban paye to purana token hi chalega (safe).
    from security import create_access_token
    out_tok = tok
    try:
        out_tok = create_access_token({"sub": str(user.id), "role": _role_val(user),
                                       "sid": payload.get("sid"),
                                       "tv": int(getattr(user, "token_version", 0) or 0)})
    except Exception:
        out_tok = tok
    _set_auth_cookie(response, out_tok)   # persistent cookie plant/refresh (fresh expiry)
    return {"access_token": out_tok, "role": _role_val(user), "name": user.name}


@router.post("/session-clear")
def auth_session_clear(response: Response):
    """Device-kick / logout ke baad persistent auth cookie ko BINA auth ke clear karo. Isse ek
    superseded (kicked) session cookie se dobara recover nahi ho paata -> 'Signed in on another
    device' modal ka baar-baar loop khatam. Hamesha ok (idempotent)."""
    _clear_auth_cookie(response)
    return {"ok": True}

def generate_user_id(name: str, db: Session) -> str:
    """Auto-generate unique user ID from name e.g. Rahul Sharma → RS001"""
    parts = name.strip().split()
    prefix = ""
    if len(parts) >= 2:
        prefix = (parts[0][0] + parts[1][0]).upper()
    elif len(parts) == 1:
        prefix = parts[0][:2].upper()
    else:
        prefix = "US"

    # Find next available number
    i = 1
    while True:
        uid = f"{prefix}{str(i).zfill(3)}"
        existing = db.query(User).filter(User.user_id == uid).first()
        if not existing:
            return uid
        i += 1

@router.post("/register", response_model=TokenResponse)
def register(req: RegisterRequest, request: Request = None, db: Session = Depends(get_db)):
    # Check if user_id taken
    existing = db.query(User).filter(User.user_id == req.user_id).first()
    if existing:
        raise HTTPException(status_code=400, detail="Yeh User ID already le li gayi hai")

    # ADMIN accounts must use a strong password (students/teachers keep their lenient rules).
    try:
        _is_admin = (getattr(req.role, "value", req.role) == "admin")
    except Exception:
        _is_admin = (str(req.role) == "admin")
    if _is_admin:
        validate_admin_password(req.password)

    # Create user
    user = User(
        name=req.name,
        user_id=req.user_id,
        password=hash_password(req.password),
        role=req.role,
        is_active=True
    )
    db.add(user)
    db.flush()

    # Create profile based on role
    if req.role == UserRole.teacher:
        profile = TeacherProfile(
            user_id=user.id,
            subjects=req.subjects or [],
            batch=req.batch or "",
            reschedule_count_this_month=0,
            reschedule_reset_month=datetime.now().month
        )
        db.add(profile)

    elif req.role == UserRole.student:
        if not req.phone:
            raise HTTPException(status_code=400, detail="Student ke liye phone number zaroori hai")
        # Check phone uniqueness
        existing_phone = db.query(StudentProfile).filter(StudentProfile.phone == req.phone).first()
        if existing_phone:
            raise HTTPException(status_code=400, detail="Yeh phone number already registered hai")
        profile = StudentProfile(
            user_id=user.id,
            phone=req.phone,
            batch=req.batch,
            subjects=req.subjects or [],
            class_name=req.class_name or "",
            is_verified=True
        )
        db.add(profile)

    db.commit()
    db.refresh(user)

    token = issue_session_token(db, user, request)
    return TokenResponse(
        access_token=token,
        role=user.role,
        name=user.name,
        user_db_id=user.id
    )

@router.post("/login", response_model=TokenResponse)
def login(req: LoginRequest, request: Request, db: Session = Depends(get_db)):
    ip = _login_guard(request, req.user_id)              # 429 if IP/user is locked out
    user = db.query(User).filter(User.user_id == req.user_id).first()
    # constant-time: unknown user still runs one verify so timing can't enumerate valid IDs
    ok = verify_password(req.password, user.password) if user else verify_dummy()
    if not user or not ok:
        _login_failed(request, ip, req.user_id)
        raise HTTPException(status_code=401, detail="User ID ya Password galat hai")
    if not user.is_active:
        raise HTTPException(status_code=403, detail="Account inactive hai. Admin se contact karein.")
    _rl.record_success(ip=ip, username=req.user_id)      # correct creds -> clear counters
    if user.role == UserRole.admin:
        _admin_ip_check(request, ip, req.user_id)        # optional admin IP allowlist (env-gated)
        _sec_log.info("ADMIN_LOGIN ok user=%s ip=%s", req.user_id, ip)

    # Session: student -> 1 phone + 1 computer slot; non-student -> no enforcement (multi-device ok).
    token = issue_session_token(db, user, request)
    # students: online/last-seen detection sp.active_session_token par depend karta hai -> set rakho
    if user.role == UserRole.student and user.student_profile:
        try:
            user.student_profile.active_session_token = token
            db.commit()
        except Exception:
            db.rollback()
    return TokenResponse(access_token=token, role=user.role, name=user.name, user_db_id=user.id)

@router.get("/me", response_model=UserOut)
def get_me(current_user=Depends(get_current_user)):
    return current_user


@router.post("/logout-all")
def logout_all(current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    """Revoke EVERY existing session of the current user on all devices (bumps token_version).
    The caller will also be logged out and must sign in again. Any role can use it for its own account."""
    try:
        current_user.token_version = int(getattr(current_user, "token_version", 0) or 0) + 1
        db.add(current_user)
        db.commit()
    except Exception:
        try: db.rollback()
        except Exception: pass
        raise HTTPException(status_code=500, detail="Sessions revoke nahi ho paaye, dobara try karein.")
    _sec_log.warning("LOGOUT_ALL user=%s new_tv=%s", getattr(current_user, "user_id", "?"), current_user.token_version)
    return {"ok": True}


@router.post("/student-precheck")
def student_precheck(req: dict, db: Session = Depends(get_db)):
    """Login step 1: phone se check karo account hai ya nahi, aur password chahiye ya nahi
    (setup_done). Frontend isi se decide karta hai — 1st time -> seedha setup, warna password."""
    from models import StudentProfile
    phone = "".join(ch for ch in str(req.get("phone") or "") if ch.isdigit())[-10:]
    if len(phone) != 10:
        return {"found": False}
    sp = db.query(StudentProfile).filter(StudentProfile.phone == phone).first()
    if not sp or not sp.user:
        return {"found": False}
    # Account par password SET hai ya nahi — isi se decide: password maango
    # (needs_password=True) ya pehli baar OTP se set karwao (False). Admin-set password
    # bhi valid password hai. (Pehle sirf setup_done dekhte the -> admin-set password wale
    # students ko galti se "Set Password" screen milti thi. Ab actual password presence par.)
    has_pw = bool((sp.user.password or "").strip())
    return {"found": True, "needs_password": has_pw, "has_password": has_pw, "name": sp.user.name}


@router.post("/student-login", response_model=TokenResponse)
def student_login(req: dict, request: Request, db: Session = Depends(get_db)):
    """Naya student login: PHONE + PASSWORD. Safe transition —
    - setup_done=True (password set kar chuka): password verify hoga.
    - setup_done=False (purana student, abhi password nahi): sirf phone se andar aa jaayega
      (login ke baad forced setup screen milegi jahan password set karega). Isse koi lock nahi hota."""
    from models import StudentProfile
    phone = "".join(ch for ch in str(req.get("phone") or "") if ch.isdigit())[-10:]
    password = (req.get("password") or "").strip()
    if len(phone) != 10:
        raise HTTPException(status_code=400, detail="Sahi 10-digit phone number daalein.")
    ip = _login_guard(request, phone)                    # brute-force gate (per IP + per phone)
    sp = db.query(StudentProfile).filter(StudentProfile.phone == phone).first()
    if not sp or not sp.user:
        raise HTTPException(status_code=404, detail="Is phone number par koi account nahi mila. Admin se contact karein.")
    user = sp.user
    if not user.is_active:
        raise HTTPException(status_code=403, detail="Account inactive hai. Admin se contact karein.")
    # SECURITY: phone-only (passwordless) login BAND. Gate ab 'password SET hai ya nahi' par hai
    # (setup_done par nahi — kyunki admin-set password wale students ka setup_done False hota tha
    # aur unhe galti se OTP/"Set Password" mil jaata tha). Jiska password SET hai -> verify hoga.
    # Jiska password hai hi nahi -> pehle OTP se set karna hoga, tab tak andar nahi.
    has_pw = bool((user.password or "").strip())
    if not has_pw:
        raise HTTPException(status_code=403,
            detail="Aapke account par abhi password set nahi hai. Login screen par 'Forgot / Set Password' dabayein, WhatsApp OTP se password set karein, phir phone + password se login karein.")
    if not password:
        raise HTTPException(status_code=401, detail="Password daalein.")
    if not verify_password(password, user.password):
        _login_failed(request, ip, phone)
        raise HTTPException(status_code=401, detail="Password galat hai. Bhool gaye ho to 'Forgot Password' dabao.")
    _rl.record_success(ip=ip, username=phone)
    # ACCOUNT DEACTIVATED (admin ne block kiya) — credentials sahi hone par bhi login na ho.
    # Structured 403 detail -> frontend ek premium blocked-popup (EN/HI) dikhata hai with the reason.
    if getattr(sp, "blocked", False):
        _reason = (getattr(sp, "block_reason", "") or "").strip()
        raise HTTPException(status_code=403, detail={
            "code": "ACCOUNT_BLOCKED",
            "reason": _reason,
            "message": "Your account has been deactivated and you cannot log in right now."
        })
    token = issue_session_token(db, user, request)
    try:
        sp.active_session_token = token
        db.commit()
    except Exception:
        db.rollback()
    return TokenResponse(access_token=token, role=user.role, name=user.name, user_db_id=user.id)


def _otp_ensure(db):
    """student_flags me otp columns (raw SQL, guarded)."""
    from sqlalchemy import text as _t
    try:
        db.execute(_t("CREATE TABLE IF NOT EXISTS student_flags (student_id INT NOT NULL PRIMARY KEY, "
                      "setup_done TINYINT DEFAULT 0, forgot_pw TINYINT DEFAULT 0, otp_code VARCHAR(10), otp_exp BIGINT)"))
        db.commit()
    except Exception:
        try: db.rollback()
        except Exception: pass
    for _st in ("ALTER TABLE student_flags ADD COLUMN otp_code VARCHAR(10)",
                "ALTER TABLE student_flags ADD COLUMN otp_exp BIGINT"):
        try:
            db.execute(_t(_st)); db.commit()
        except Exception:
            try: db.rollback()
            except Exception: pass


@router.post("/forgot-send-otp")
def forgot_send_otp(req: dict, db: Session = Depends(get_db)):
    """Login screen se — phone daalke OTP seedha student ke WhatsApp par (approved 'otp1' template).
    Koi admin request nahi. OTP 6-digit, 5 min valid."""
    from models import StudentProfile
    from sqlalchemy import text as _t
    import random, time
    phone = "".join(ch for ch in str(req.get("phone") or "") if ch.isdigit())[-10:]
    if len(phone) != 10:
        raise HTTPException(status_code=400, detail="Sahi 10-digit phone number daalein.")
    sp = db.query(StudentProfile).filter(StudentProfile.phone == phone).first()
    if not sp:
        raise HTTPException(status_code=404, detail="Is phone par koi account nahi mila. Admin se contact karein.")
    _otp_ensure(db)
    now = int(time.time())
    otp = str(random.randint(100000, 999999))
    exp = now + 300
    try:
        _r = db.execute(_t("SELECT otp_code, otp_exp FROM student_flags WHERE student_id=:i"), {"i": sp.id}).first()
        # Agar pichhla OTP abhi-abhi (90s ke andar) bana tha aur valid hai -> WAHI dobara bhejo,
        # naya generate mat karo. Isse: (1) student ne 2-3 baar "Send OTP" dabaya to sabhi
        # messages me EK HI code jaata hai (confusion nahi), (2) Meta ko kam naye auth-messages
        # jaate hain -> number ki quality rating girti nahi -> delivery behtar hoti hai.
        if _r and _r[0] and int(_r[1] or 0) - now > 210:
            otp = str(_r[0]); exp = int(_r[1])
        elif _r:
            db.execute(_t("UPDATE student_flags SET otp_code=:c, otp_exp=:e WHERE student_id=:i"),
                       {"c": otp, "e": exp, "i": sp.id})
        else:
            db.execute(_t("INSERT INTO student_flags (student_id, setup_done, forgot_pw, otp_code, otp_exp) VALUES (:i,0,0,:c,:e)"),
                       {"i": sp.id, "c": otp, "e": exp})
        db.commit()
    except Exception:
        try: db.rollback()
        except Exception: pass
        raise HTTPException(status_code=500, detail="OTP save nahi ho paya. Dobara koshish karein.")
    # WhatsApp par bhejo (approved OTP template — {{1}} = OTP, button me bhi OTP)
    ok, detail = False, "not attempted"
    try:
        import whatsapp as W
        tmpl = W.otp_template()
        ok, detail = W.send(phone, template=tmpl, params=[otp], name=((sp.user.name if sp.user else None) or "Student"), button_otp=otp)
        try:
            print("[OTP] to %s | template=%s | ok=%s | detail=%s" % (phone, tmpl, ok, str(detail)[:400]))
        except Exception:
            pass
    except Exception as e:
        ok, detail = False, str(e)
    if not ok:
        raise HTTPException(status_code=502, detail="OTP abhi WhatsApp par bhej nahi paaye. Thodi der me dobara koshish karein, ya apne teacher/admin se sampark karein.")
    return {"ok": True, "message": "OTP aapke WhatsApp par bhej diya gaya hai (5 minute valid). WhatsApp par MVS Foundation se aaya message dekhein — 1-2 minute me na mile to ek baar dobara 'Send OTP' dabayein."}


@router.post("/forgot-verify-otp")
def forgot_verify_otp(req: dict, request: Request = None, db: Session = Depends(get_db)):
    """OTP + naya password verify karke reset. Sahi OTP par password badal jaata hai."""
    from models import StudentProfile
    from sqlalchemy import text as _t
    from security import hash_password
    import time
    phone = "".join(ch for ch in str(req.get("phone") or "") if ch.isdigit())[-10:]
    otp = (req.get("otp") or "").strip()
    new_pw = (req.get("new_password") or "").strip()
    if len(phone) != 10:
        raise HTTPException(status_code=400, detail="Sahi phone number daalein.")
    if len(new_pw) < 4:
        raise HTTPException(status_code=400, detail="Naya password kam se kam 4 characters ka ho.")
    _otp_key = "otp:" + phone                              # separate lockout bucket from login
    ip = _login_guard(request, _otp_key)                   # stops OTP code brute-forcing
    sp = db.query(StudentProfile).filter(StudentProfile.phone == phone).first()
    if not sp or not sp.user:
        raise HTTPException(status_code=404, detail="Account nahi mila.")
    try:
        r = db.execute(_t("SELECT otp_code, otp_exp FROM student_flags WHERE student_id=:i"), {"i": sp.id}).first()
    except Exception:
        r = None
    if not r or not r[0]:
        raise HTTPException(status_code=400, detail="OTP nahi mila — dobara 'Send OTP' dabayein.")
    if str(r[0]) != otp:
        _login_failed(request, ip, _otp_key)
        raise HTTPException(status_code=400, detail="OTP galat hai.")
    _rl.record_success(ip=ip, username=_otp_key)
    if int(r[1] or 0) < int(time.time()):
        raise HTTPException(status_code=400, detail="OTP expire ho gaya — dobara bhejein.")
    sp.user.password = hash_password(new_pw)
    sp.plain_password = new_pw
    try:
        db.execute(_t("UPDATE student_flags SET otp_code=NULL, otp_exp=NULL, setup_done=1 WHERE student_id=:i"), {"i": sp.id})
    except Exception:
        pass
    db.commit()
    return {"ok": True, "message": "Password reset ho gaya. Ab naye password se login karein."}

@router.get("/generate-uid")
def gen_uid(name: str, db: Session = Depends(get_db)):
    """Admin use — auto-generate user ID from name"""
    return {"user_id": generate_user_id(name, db)}

@router.get("/lookup-by-phone")
def lookup_by_phone(phone: str, db: Session = Depends(get_db)):
    """Student onboarding — phone se apni credentials fetch karein"""
    from models import StudentProfile
    phone = phone.strip()
    sp = db.query(StudentProfile).filter(StudentProfile.phone == phone).first()
    if not sp or not sp.user:
        return {"found": False}
    return {
        "found": True,
        "name": sp.user.name,
        "user_id": sp.user.user_id,
        "password": sp.plain_password or ""
    }


# ==================================================== MVS PORTAL SSO ONBOARDING
# Class Manager (MVS Portal) se aane wale students: agar CRM me already hain to
# seedha login; nahi hain (aur portal par class-access UNLOCKED hai) to unki
# details portal se auto-fetch hoti hain — student sirf apna BATCH chunta hai.
import os as _os, hmac as _hmac, hashlib as _hashlib, base64 as _b64, json as _sjson


def _sso_phone(payload):
    """Token (signed) ya seedha phone se mobile nikaalo. (phone, error) return."""
    token = (payload.get("token") or "").strip()
    if token and "." in token:
        secret = (_os.getenv("CRM_SSO_SECRET") or _os.getenv("CRON_SECRET") or "").encode()
        try:
            p64, sig = token.split(".", 1)
            pad = p64 + "=" * (-len(p64) % 4)
            pj = _sjson.loads(_b64.urlsafe_b64decode(pad))
            if secret:
                want = _b64.urlsafe_b64encode(
                    _hmac.new(secret, p64.encode(), _hashlib.sha256).digest()
                ).rstrip(b"=").decode()
                if not _hmac.compare_digest(want, sig):
                    return None, "Invalid login link. Please open Class Manager from the MVS Portal again."
            if pj.get("x") and float(pj["x"]) < datetime.now().timestamp() * 1000:
                return None, "This login link has expired. Please open Class Manager from the MVS Portal again."
            ph = "".join(ch for ch in str(pj.get("m") or "") if ch.isdigit())[-10:]
            if len(ph) == 10:
                return ph, None
        except Exception:
            return None, "Invalid login link."
    ph = "".join(ch for ch in str(payload.get("phone") or "") if ch.isdigit())[-10:]
    if len(ph) == 10:
        return ph, None
    return None, "Phone number missing."


def _portal_batches(class_level, session):
    """MVS Portal student ko sirf uske session + class ke batches dikhte hain.
       April/October  -> LIVE  : Lakshya (12) / Udaan (10)
       On Demand/SYC  -> REC.  : Safalta (12) / Jeet (10)
       Manzil aur Aarambh sirf MVS App ke liye hain — portal students ko kabhi nahi."""
    t = "".join(ch for ch in (session or "").lower() if ch.isalnum())
    syc = ("ondemand" in t) or ("syc" in t)
    cls = str(class_level or "")
    if syc:
        names = ["Safalta Batch"] if cls != "10" else ["Jeet Batch"]
        if cls not in ("10", "12"):
            names = ["Safalta Batch", "Jeet Batch"]
        mode = "rec"
    else:
        if cls == "10":
            names = ["Udaan Class 10"]
        elif cls == "12":
            names = ["Lakshya Science", "Lakshya Commerce", "Lakshya Arts"]
        else:
            names = ["Lakshya Science", "Lakshya Commerce", "Lakshya Arts", "Udaan Class 10"]
        mode = "live"
    from student_routes import STUDENT_BATCHES
    return [{"name": n, "class_level": STUDENT_BATCHES[n][0], "mode": mode}
            for n in names if n in STUDENT_BATCHES]


@router.post("/sso-lookup")
def sso_lookup(payload: dict, db: Session = Depends(get_db)):
    phone, err = _sso_phone(payload or {})
    if err:
        raise HTTPException(status_code=400, detail=err)
    sp = db.query(StudentProfile).filter(StudentProfile.phone == phone).first()
    if sp and sp.user:
        # PRIORITY RULE: student MVS Portal se aa raha hai -> uska source hamesha
        # mvs_portal ho jata hai (chahe pehle sheet/MVS App se add hua ho), aur
        # uska data portal se refresh ho jata hai.
        if (getattr(sp, "source", None) or "mvs_app") != "mvs_portal":
            try:
                from admin_routes import _sync_one_from_portal
                if _sync_one_from_portal(sp, db):
                    db.commit()
            except Exception:
                db.rollback()
        return {"found": True, "name": sp.user.name,
                "user_id": sp.user.user_id, "password": sp.plain_password or ""}
    # CRM me nahi — MVS Portal se details
    from ext_materials import portal_fetch_student, portal_probe_student
    st = portal_fetch_student(phone)
    if not st:
        code, msg = portal_probe_student(phone)
        return {"found": False, "portal": False, "reason": code, "detail": msg}
    if not st["unlocked"]:
        return {"found": False, "portal": True, "locked": True, "name": st["name"]}
    batches = _portal_batches(st["class_level"], st["session"])
    return {"found": False, "portal": True, "locked": False,
            "profile": {"name": st["name"], "phone": phone, "class_level": st["class_level"],
                        "medium": st["medium"], "subjects": st["subjects"], "session": st["session"]},
            "batches": batches}


@router.post("/sso-register")
def sso_register(payload: dict, request: Request = None, db: Session = Depends(get_db)):
    phone, err = _sso_phone(payload or {})
    if err:
        raise HTTPException(status_code=400, detail=err)
    batch_name = (payload.get("batch_name") or "").strip()
    from student_routes import STUDENT_BATCHES
    if batch_name not in STUDENT_BATCHES:
        raise HTTPException(status_code=400, detail="Please select a valid batch")
    if batch_name in ("Manzil Batch", "Aarambh Batch"):
        raise HTTPException(status_code=400,
                            detail="This batch is not available for MVS Portal students.")
    # already exists? (double-tap safety)
    sp = db.query(StudentProfile).filter(StudentProfile.phone == phone).first()
    if sp and sp.user:
        token = issue_session_token(db, sp.user, request)
        return {"access_token": token, "role": "student", "name": sp.user.name, "existing": True}
    # portal par verify (server-to-server — spoof-proof)
    from ext_materials import portal_fetch_student
    st = portal_fetch_student(phone)
    if not st:
        raise HTTPException(status_code=404, detail="No MVS Portal student found for this phone. Please contact the admin.")
    if not st["unlocked"]:
        raise HTTPException(status_code=403, detail="Your class access is not unlocked yet. Please contact the admin.")
    allowed = {b["name"] for b in _portal_batches(st["class_level"], st["session"])}
    if batch_name not in allowed:
        raise HTTPException(status_code=400,
                            detail="This batch is not available for your class/session. Please pick one of the shown batches.")
    name = st["name"] or ("Student " + phone[-4:])
    # Collision-safe user_id allotment: agar ek se zyada students ek saath onboard karein
    # to bhi 'Duplicate entry ... user_id' par kabhi 500 na aaye. Highest MVSS id NUMERICALLY
    # nikaalo (length pehle taaki 5-digit id 4-digit se bada gine), phir savepoint-retry ke
    # saath insert — race me next free number apne-aap try ho jaata hai.
    from sqlalchemy.exc import IntegrityError as _IErr
    from sqlalchemy import func as _func
    import re as _re
    _mx = (db.query(User.user_id).filter(User.user_id.like("MVSS%"))
           .order_by(_func.length(User.user_id).desc(), User.user_id.desc()).first())
    _ctr = 1
    if _mx and _mx[0]:
        _m = _re.match(r"MVSS(\d+)", _mx[0])
        if _m:
            _ctr = int(_m.group(1)) + 1
    u = None; cand = None
    for _try in range(20):
        cand = "MVSS%04d" % _ctr; _ctr += 1
        _sp = db.begin_nested()
        try:
            u = User(name=name, user_id=cand, password=hash_password(phone),
                     role=UserRole.student, is_active=True)
            db.add(u); db.flush()
            _sp.commit()
            break
        except _IErr:
            _sp.rollback(); u = None
    if u is None:
        raise HTTPException(status_code=503,
                            detail="Could not allocate a student ID right now. Please try again.")
    db.add(StudentProfile(user_id=u.id, phone=phone,
                          subjects=st["subjects"] or [],
                          class_level=st["class_level"] or STUDENT_BATCHES[batch_name][0],
                          medium=st["medium"], batch_name=batch_name,
                          class_name="", is_verified=True, plain_password=phone,
                          source="mvs_portal"))
    db.commit()
    token = issue_session_token(db, u, request)
    return {"access_token": token, "role": "student", "name": name, "user_id": cand}


# ==================================================== PRESENCE (all roles)
SESSION_IDLE_MIN = 3      # no ping for this long => the session is considered over


@router.post("/ping")
def presence_ping(payload: dict = None, request: Request = None,
                  db: Session = Depends(get_db), current_user=Depends(get_current_user)):
    """Heartbeat from any logged-in user. Keeps the live view fresh, records which
    section they are on, and starts a new session row after an idle gap (which is
    what makes the login count meaningful)."""
    from models import UserSession
    from datetime import timedelta
    payload = payload or {}
    page = (payload.get("page") or "").strip()[:40] or None
    now = datetime.now()
    role = getattr(current_user.role, "value", str(current_user.role))
    s = db.query(UserSession).filter(
        UserSession.user_id == current_user.id,
        UserSession.ended_at == None).order_by(UserSession.last_seen.desc()).first()
    # THROTTLE: agar session abhi-abhi (<15s) update hui hai to skip — multiple tabs same row
    # ko concurrently update karke user_sessions par deadlock (1213) la rahe the. Presence
    # best-effort hai, isliye skip safe hai.
    if s and s.last_seen and (now - s.last_seen).total_seconds() < 15 and (now - s.last_seen) <= timedelta(minutes=SESSION_IDLE_MIN):
        return {"ok": True}
    # this ping only fires while the tab is visible (client guards visibility), so it counts as active
    if s and s.last_seen and (now - s.last_seen) <= timedelta(minutes=SESSION_IDLE_MIN):
        s.last_seen = now
        s.last_active = now
        if page:
            s.current_page = page
    else:
        s = UserSession(user_id=current_user.id, role=role, started_at=now,
                        last_seen=now, last_active=now, current_page=page,
                        ip=(request.client.host if request and request.client else None))
        db.add(s)
    # keep the student's own columns in sync (used elsewhere)
    if role == "student":
        sp = db.query(StudentProfile).filter(StudentProfile.user_id == current_user.id).first()
        if sp:
            if not sp.session_start or not sp.last_seen or (now - sp.last_seen) > timedelta(minutes=SESSION_IDLE_MIN):
                sp.session_start = now
            sp.last_seen = now
    # a deadlock / lock-wait on the presence write must NEVER 500 the ping (warna frontend
    # ise auth-fail samajh ke logout kar deta tha) — best-effort commit.
    try:
        db.commit()
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass
    return {"ok": True}


@router.post("/logout")
def presence_logout(response: Response, db: Session = Depends(get_db), current_user=Depends(get_current_user)):
    """Close the user's open session(s) on logout so the NEXT login starts a fresh
    live-duration from 0 (instead of reusing the old started_at) and they immediately
    drop off the Live Users view."""
    _clear_auth_cookie(response)   # persistent auth cookie bhi hata do (explicit logout)
    from models import UserSession
    now = datetime.now()
    try:
        db.query(UserSession).filter(
            UserSession.user_id == current_user.id,
            UserSession.ended_at == None
        ).update({UserSession.ended_at: now, UserSession.last_seen: now},
                 synchronize_session=False)
        role = getattr(current_user.role, "value", str(current_user.role))
        if role == "student":
            sp = db.query(StudentProfile).filter(StudentProfile.user_id == current_user.id).first()
            if sp:
                sp.last_seen = now
        db.commit()
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass
    return {"ok": True}
