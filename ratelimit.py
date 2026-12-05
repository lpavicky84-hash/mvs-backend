"""
MVS — lightweight in-memory brute-force guard for login/OTP endpoints.

Why in-memory (not DB): login checks must be fast and must NOT add write-contention to
MySQL on every attempt. Counters auto-expire, so a restart simply clears them (fail-open,
never locks a legitimate admin out permanently). For a single app instance (Railway default)
this is effective anti-brute-force. If the app is scaled to many instances later, move this
to Redis — the function surface here stays the same.

Design:
  - Track failures per IP and per username in a sliding window.
  - After MAX_FAILS within WINDOW, lock that key for LOCK_SECS (auto-expires).
  - A login attempt is blocked if EITHER its IP or its username is locked.
  - On success, both keys are cleared.
Nothing here raises; callers decide the HTTP response, so it can never break a flow.
"""
import time
import threading

MAX_FAILS = 6          # failures allowed inside the window before a lock kicks in
WINDOW = 900           # 15 minutes — rolling window for counting failures
LOCK_SECS = 900        # 15 minutes — how long a key stays locked after tripping
_MAX_KEYS = 20000      # hard cap so the dicts can never grow unbounded

_LOCK = threading.Lock()
_FAILS = {}            # key -> [timestamps]
_LOCKED = {}           # key -> unlock_epoch


def _now():
    return time.time()


def _prune_locked(now):
    if len(_LOCKED) <= _MAX_KEYS and len(_FAILS) <= _MAX_KEYS:
        return
    for k in [k for k, v in list(_LOCKED.items()) if v <= now]:
        _LOCKED.pop(k, None)
    for k in [k for k, v in list(_FAILS.items()) if not v or v[-1] < now - WINDOW]:
        _FAILS.pop(k, None)


def _retry_after(key, now):
    until = _LOCKED.get(key)
    if until and until > now:
        return int(until - now)
    if until:
        _LOCKED.pop(key, None)
    return 0


def client_ip(request):
    """Real client IP behind Railway/any proxy: first X-Forwarded-For hop, else peer."""
    try:
        xff = request.headers.get("x-forwarded-for") or ""
        if xff:
            return xff.split(",")[0].strip()[:64]
        xr = request.headers.get("x-real-ip")
        if xr:
            return xr.strip()[:64]
        return (request.client.host if request and request.client else "?")[:64]
    except Exception:
        return "?"


def locked_for(ip=None, username=None):
    """Return seconds remaining if IP or username is currently locked, else 0."""
    now = _now()
    with _LOCK:
        worst = 0
        for key in ("ip:" + (ip or ""), "user:" + ((username or "").strip().lower())):
            if key in ("ip:", "user:"):
                continue
            worst = max(worst, _retry_after(key, now))
        return worst


def record_failure(ip=None, username=None):
    """Record one failed attempt against IP and username; lock a key if it trips the threshold.
    Returns seconds-locked if a lock was triggered (for the message), else 0."""
    now = _now()
    triggered = 0
    with _LOCK:
        _prune_locked(now)
        keys = []
        if ip:
            keys.append("ip:" + ip)
        if username:
            keys.append("user:" + username.strip().lower())
        for key in keys:
            arr = [t for t in _FAILS.get(key, []) if t > now - WINDOW]
            arr.append(now)
            _FAILS[key] = arr[-MAX_FAILS * 3:]      # bound the list length
            if len(arr) >= MAX_FAILS:
                _LOCKED[key] = now + LOCK_SECS
                _FAILS[key] = []                     # reset counter once locked
                triggered = LOCK_SECS
    return triggered


def record_success(ip=None, username=None):
    """Clear counters/locks for this IP and username after a correct login."""
    with _LOCK:
        for key in (("ip:" + ip) if ip else None, ("user:" + username.strip().lower()) if username else None):
            if key:
                _FAILS.pop(key, None)
                _LOCKED.pop(key, None)
