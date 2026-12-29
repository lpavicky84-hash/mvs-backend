"""Protect the synchronous DB pool and thread pool before FastAPI resolves dependencies."""
import asyncio
import logging
import time

from sqlalchemy.exc import TimeoutError as PoolTimeout
from starlette.responses import JSONResponse

_log = logging.getLogger("mvs")
_busy = {}
_SIGN_IN = {"/api/auth/" + name for name in
            ("login", "student-login", "student-precheck", "session", "me", "sso-lookup")}
_PINGS = {"/api/auth/ping", "/api/student/ping"}


def _lane(method, path):
    if path in _PINGS or (method == "GET" and path.endswith(
            ("/notifications/head", "/notifications", "/team-chat-unread"))):
        return "poll"
    if path in _SIGN_IN or (method == "POST" and
            path.startswith(("/api/student/", "/api/public/exam/")) and
            path.endswith(("/start", "/save", "/submit", "/submit-answer", "/submit-staged"))):
        return "priority"
    return "normal"


def _overload(lane):
    # Log pressure, never request bodies, tokens, URLs or user identifiers.
    now = time.monotonic()
    last, count = _busy.get(lane, (-float("inf"), 0))
    count += 1
    if now - last >= 15:
        _log.warning("Portal capacity busy lane=%s rejections=%d", lane, count)
        last, count = now, 0
    _busy[lane] = last, count
    poll = lane == "poll"
    return JSONResponse(
        {"detail": "Service is busy. Please try again shortly."},
        status_code=429 if poll else 503,
        headers={"Retry-After": "15" if poll else "3", "Cache-Control": "no-store"},
    )


async def _pool_timeout(request, exc):
    return _overload("database")


class PortalCapacity:
    """One instance per worker. Leave space in the 30-slot pool for internal jobs.

    Polls share the ordinary budget, and ordinary traffic cannot take the last
    six slots. Bound each queue independently. Waiting takes no worker thread.
    """
    def __init__(self, app, *, total=24, normal=18, polls=6):
        self.app = app
        overall = asyncio.Semaphore(total)
        ordinary = asyncio.Semaphore(normal)
        self.lanes = {
            "priority": ((overall,), 4.0, 48),
            "normal": ((ordinary, overall), 1.75, 64),
            "poll": ((asyncio.Semaphore(polls), ordinary, overall), 0.35, 24),
        }
        self.waiting = dict.fromkeys(self.lanes, 0)

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] == "OPTIONS":
            return await self.app(scope, receive, send)
        path = scope["path"].rstrip("/")
        # Keep the public shell, static files and liveness available independently.
        if not path.startswith(("/api/", "/r2-", "/answer-check", "/t/")):
            return await self.app(scope, receive, send)
        lane = _lane(scope["method"], path)
        gates, seconds, limit = self.lanes[lane]
        if self.waiting[lane] >= limit:
            return await _overload(lane)(scope, receive, send)
        acquired = []
        try:
            self.waiting[lane] += 1
            try:
                async with asyncio.timeout(seconds):
                    for gate in gates:
                        await gate.acquire()
                        acquired.append(gate)
            except TimeoutError:
                # No dependency, body reader or endpoint has run yet.
                pass
            finally:
                self.waiting[lane] -= 1
            if len(acquired) != len(gates):
                return await _overload(lane)(scope, receive, send)
            # Never time out or retry a write once the handler has started.
            return await self.app(scope, receive, send)
        finally:
            for gate in reversed(acquired):
                gate.release()


def install_capacity(app):
    app.add_middleware(PortalCapacity)
    app.add_exception_handler(PoolTimeout, _pool_timeout)
