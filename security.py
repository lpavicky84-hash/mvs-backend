import os
from datetime import datetime, timedelta
from typing import Optional
from jose import JWTError, jwt
from passlib.context import CryptContext
from fastapi import Depends, HTTPException, status, Request
from fastapi.security import OAuth2PasswordBearer
from sqlalchemy.exc import DBAPIError, ResourceClosedError
from sqlalchemy.orm import Session
from database import get_db
from dotenv import load_dotenv

load_dotenv()

# Use the configured signing key on every worker. Never fall back to a
# source-controlled key if an environment is misconfigured.
SECRET_KEY = os.environ["SECRET_KEY"]
if not SECRET_KEY.strip():
    raise RuntimeError("SECRET_KEY must be configured")
SECRET_IS_WEAK = len(SECRET_KEY) < 24
ALGORITHM = "HS256"
# "Ek baar login -> explicit logout tak kabhi logout na ho" (owner requirement). Token kam se kam
# 1 SAAL valid rehta hai. Agar prod env (Railway) ne ACCESS_TOKEN_EXPIRE_HOURS ko chhota (e.g. 24)
# set kar rakha tha, to wahi "24 ghante baad logout" / "refresh pe logout (purani session)" ka
# karan tha -> yahan FLOOR laga diya taaki chhoti value override ho jaye. Sliding refresh
# (/api/auth/session har app-load pe fresh token deta hai) ke saath session practically permanent.
_MIN_EXPIRE_HOURS = 8760   # 365 days
try:
    _ENV_EXPIRE_HOURS = int(os.getenv("ACCESS_TOKEN_EXPIRE_HOURS", 0) or 0)
except Exception:
    _ENV_EXPIRE_HOURS = 0
ACCESS_TOKEN_EXPIRE_HOURS = max(_ENV_EXPIRE_HOURS, _MIN_EXPIRE_HOURS)

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/auth/login", auto_error=False)

def _pw_bytes(password: str) -> bytes:
    # bcrypt only uses the first 72 bytes — truncate to avoid ValueError on bcrypt 4.x
    return (password or "").encode("utf-8")[:72]


def hash_password(password: str) -> str:
    # Use bcrypt directly (version-independent). passlib's bcrypt backend self-test
    # breaks on newer bcrypt builds ("password cannot be longer than 72 bytes"), which
    # would make every teacher/student add fail. Direct bcrypt avoids that entirely.
    try:
        import bcrypt as _bcrypt
        return _bcrypt.hashpw(_pw_bytes(password), _bcrypt.gensalt()).decode("utf-8")
    except Exception:
        return pwd_context.hash((password or "")[:72])


def verify_password(plain: str, hashed: str) -> bool:
    try:
        import bcrypt as _bcrypt
        return _bcrypt.checkpw(_pw_bytes(plain), (hashed or "").encode("utf-8"))
    except Exception:
        try:
            return pwd_context.verify((plain or "")[:72], hashed)
        except Exception:
            return False

def create_access_token(data: dict, expires_delta: Optional[timedelta] = None):
    import uuid as _uuid
    to_encode = data.copy()
    now = datetime.utcnow()
    expire = now + (expires_delta or timedelta(hours=ACCESS_TOKEN_EXPIRE_HOURS))
    # iat (issued-at) + jti (unique token id) harden the token WITHOUT breaking old ones:
    # decode/get_current_user never *require* them, so tokens minted before this still validate.
    to_encode.update({"exp": expire, "iat": now, "jti": _uuid.uuid4().hex})
    return jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)


# A pre-computed bcrypt hash of a random string. When a login names an unknown user we still run
# one verify against this so "no such user" and "wrong password" take ~the same time — closes the
# timing side-channel that lets an attacker enumerate valid user IDs.
_DUMMY_HASH = "$2b$12$5oHjaUYe1.b8bb7jhlnCCO89VYssWIwNtilkT7gkwNQG579ukqwum"


def verify_dummy():
    """Constant-work no-op verify for unknown users (timing equalisation). Always False."""
    try:
        import bcrypt as _bcrypt
        _bcrypt.checkpw(b"x", _DUMMY_HASH.encode("utf-8"))
    except Exception:
        pass
    return False


# ---- Single-session (all roles) ----
# Code the frontend looks for to show the "signed in on another device" message.
SESSION_SUPERSEDED = "SESSION_SUPERSEDED"


def _role_val(user):
    try:
        return getattr(user.role, "value", user.role)
    except Exception:
        return None


def _ua_is_mobile(request):
    """User-Agent se phone/tablet vs computer pehchano. Phone => mobile slot, warna computer slot.
    (iPad iPadOS 13+ Mac jaisa UA bhejta hai -> computer slot, theek hai.)"""
    try:
        ua = (request.headers.get("user-agent") or "") if request is not None else ""
    except Exception:
        ua = ""
    import re as _re
    return bool(_re.search(r"(Mobile|Android|iPhone|iPod|Windows Phone|BlackBerry|Opera Mini|IEMobile|webOS)", ua or "", _re.I))


def issue_session_token(db, user, request=None):
    """Login ke waqt call karo: naya random session-id (sid) banata hai aur token me daal ke return.
    - STUDENT: do slot — 1 mobile + 1 computer. Login ki device-type ka slot naye sid se replace hota
      hai (doosra slot waisa hi rehta hai) -> ek phone + ek computer saath; usi type ki nayi device
      purani ko logout karti hai. Teen device (2 phone / 2 computer) kabhi saath active nahi.
    - NON-STUDENT (teacher/admin/production/editor/youtuber/graphics): koi single-session enforce NAHI
      -> ek saath kitni bhi device par login chal sakta hai (team ki problem fix)."""
    import uuid, json
    sid = uuid.uuid4().hex
    token = create_access_token({"sub": str(user.id), "role": user.role, "sid": sid,
                                 "tv": int(getattr(user, "token_version", 0) or 0)})
    # Admin SIDs are informational and are not enforced as device slots.
    # A locked users row must not block sign-in for a nonessential last-SID
    # update. The signed admin token still carries sid and token_version.
    # get_current_user checks the account and version on authenticated calls.
    if _role_val(user) == "admin":
        return token
    if _role_val(user) == "teacher":
        # A disable or reset can land while the password is being verified.
        # Record this login only for the active account/version just checked.
        # The conditional write also serializes with a concurrent disable.
        from models import User, UserRole
        changed = (db.query(User).filter(User.id == user.id, User.role == UserRole.teacher,
                                         User.is_active.is_(True), User.token_version == user.token_version)
                   .update({User.active_session_token: sid, User.active_sessions: None},
                           synchronize_session=False))
        if not changed:
            db.rollback()
            raise HTTPException(status_code=403, detail="Account access changed. Please sign in again or contact your admin.")
        db.commit()
        return token
    try:
        if _role_val(user) == "student":
            slot = "m" if _ua_is_mobile(request) else "d"
            cur = {}
            try:
                cur = json.loads(getattr(user, "active_sessions", None) or "{}")
                if not isinstance(cur, dict):
                    cur = {}
            except Exception:
                cur = {}
            cur[slot] = sid
            cur = {k: cur[k] for k in ("m", "d") if cur.get(k)}
            user.active_sessions = json.dumps(cur)
            user.active_session_token = sid   # legacy/online-detect field (students)
        else:
            # other staff: store last sid for info, but get_current_user ismein enforce NAHI karta
            user.active_session_token = sid
            user.active_sessions = None
        db.add(user)
        db.commit()
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass
    return token

def decode_token(token: str) -> dict:
    try:
        return jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
    except JWTError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token invalid ya expire ho gaya"
        )

def _load_auth_user(db, model, uid):
    """Release a fresh session's auth SELECT before waiting on the endpoint.

    Never end a transaction owned by another dependency or a caller. The
    request's own ORM identity must still support lazy loads, refresh and writes.
    """
    if (not isinstance(db, Session) or db.in_transaction() or db.identity_map
            or not getattr(db, "autobegin", True)):
        return db.query(model).filter(model.id == uid).first()

    for attempt in range(2):
        try:
            user = db.query(model).filter(model.id == uid).first()
        except (DBAPIError, ResourceClosedError) as err:
            db.rollback()
            # Only retry a dropped connection once. Do not multiply lock waits,
            # pool timeouts or database outages into repeated authentication reads.
            if attempt or (isinstance(err, DBAPIError) and not err.connection_invalidated):
                raise
            continue
        except Exception:
            db.rollback()
            raise
        break

    # Do not discard work from custom session hooks. Otherwise detach before
    # rollback so reading role/id/session fields does not start another SELECT.
    if db.new or db.dirty or db.deleted:
        return user
    if user is not None:
        db.expunge(user)
    db.rollback()
    if user is not None:
        db.add(user)  # Reattach a persistent identity without checking out a connection.
    return user


def get_current_user(request: Request, token: str = Depends(oauth2_scheme), db: Session = Depends(get_db)):
    from models import User
    # Authorization header primary; agar na ho (jaise <img src> / window.open jo header nahi
    # bhej sakte) to ?t= / ?token= query se lo. Isse R2 file seedha browser se load ho jaati.
    if not token:
        token = request.query_params.get("t") or request.query_params.get("token")
    if not token:
        # iOS "Add to Home Screen" PWA par localStorage relaunch pe kho sakti hai -> student
        # logout dikhta tha. Login par server ne jo persistent httpOnly cookie (mvs_auth) set ki
        # thi usse auth kar lo -> session bulletproof bana rehta hai.
        try:
            token = request.cookies.get("mvs_auth")
        except Exception:
            token = None
    if not token:
        raise HTTPException(status_code=401, detail="Not authenticated")
    payload = decode_token(token)
    user_id = payload.get("sub")
    if not user_id:
        raise HTTPException(status_code=401, detail="Invalid token")
    # Propagate database outages to the API error handler, never as 401.
    user = _load_auth_user(db, User, int(user_id))
    if user and _role_val(user) == "teacher" and not user.is_active:
        raise HTTPException(status_code=401, detail="SESSION_REVOKED")
    if not user or not user.is_active:
        raise HTTPException(status_code=401, detail="User nahi mila ya inactive hai")
    # "LOGOUT ALL DEVICES" — token ki tv (token_version) user ke current token_version se match honi
    # chahiye. Backward-safe: dono default 0, aur sirf bump (logout-all) ke BAAD purane tokens (jinki
    # tv chhoti/missing hai) reject hote hain -> har device se instant logout. Sabhi roles par.
    # Match /auth/session, including legacy tokens without tv. A malformed
    # version must never fall through as authenticated.
    if str(payload.get("tv", 0) or 0) != str(user.token_version or 0):
        raise HTTPException(status_code=401, detail="SESSION_REVOKED")
    # SESSION ENFORCEMENT — sirf STUDENTS par (Class Manager). Baaki sabhi roles
    # (teacher/admin/production/editor/youtuber/graphics) par KOI enforcement nahi ->
    # ek saath multiple device par login allowed (team ki problem fix).
    # Student: token ka sid do allowed slots (mobile/computer) me se kisi se match hona chahiye.
    # Backward-safe: active_sessions set na ho (purane logged-in student / bina-sid token) to kick NAHI.
    try:
        if _role_val(user) == "student":
            _tok_sid = payload.get("sid")
            if _tok_sid:
                import json
                _raw = getattr(user, "active_sessions", None)
                if _raw:
                    try:
                        _slots = json.loads(_raw) or {}
                    except Exception:
                        _slots = {}
                    _valid = set(v for v in _slots.values() if v)
                    if _valid and _tok_sid not in _valid:
                        raise HTTPException(status_code=401, detail=SESSION_SUPERSEDED)
    except HTTPException:
        raise
    except Exception:
        pass
    if _role_val(user) == "admin" and getattr(user, "allowed_sections", ()) is not None:
        # Shared by the admin, production, support, and standalone feature routers.
        from admin_routes import check_admin_request
        check_admin_request(request, user)
    return user

def require_role(*roles):
    def checker(current_user=Depends(get_current_user)):
        if current_user.role not in roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Access denied. Required roles: {roles}"
            )
        return current_user
    return checker

get_teacher = require_role("teacher")
get_admin   = require_role("admin")
get_student = require_role("student")
get_any     = require_role("admin", "teacher", "student")

# ---- Production ecosystem role guards ----
get_production_manager = require_role("production_manager")
get_editor             = require_role("editor")
get_youtuber           = require_role("youtuber")
get_graphics           = require_role("graphics")
# Admin has oversight over the whole production ecosystem.
get_pm_or_admin        = require_role("production_manager", "admin")
get_production_any     = require_role(
    "admin", "production_manager", "editor", "youtuber", "graphics")
