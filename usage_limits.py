"""In-memory usage limits for free and Career Pro AI features.

Counts live in this process only (one gunicorn worker), so a deploy or restart
clears them. That is acceptable: the goal is to stop scripts and runaway use
from burning AI quota or CPU, not to bill anyone.
"""
from __future__ import annotations

import re
import threading
import time
from collections import defaultdict, deque

from flask import request

DAY = 24 * 3600
_hits: dict[str, deque] = defaultdict(deque)
_lock = threading.Lock()


def client_ip() -> str:
    fwd = (request.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
    return fwd or (request.remote_addr or "unknown")


def device_id(value) -> str:
    """Random per-browser id the frontend keeps in localStorage."""
    value = str(value or "").strip()
    return value if re.fullmatch(r"[A-Za-z0-9_-]{16,64}", value) else ""


def reserve(limits: list[tuple[str, int, int]]) -> float | None:
    """Record one hit on every (key, limit, window) if all are under their limit.

    Returns a stamp to give the hit back with release(), or None when any limit
    is already reached (nothing is recorded in that case).
    """
    now = time.time()
    with _lock:
        for key, limit, window in limits:
            q = _hits[key]
            while q and now - q[0] > window:
                q.popleft()
            if len(q) >= limit:
                return None
        for key, _limit, _window in limits:
            _hits[key].append(now)
        return now


def release(limits: list[tuple[str, int, int]], stamp: float | None) -> None:
    """Give a reserved hit back (the work failed, so it should not count)."""
    if stamp is None:
        return
    with _lock:
        for key, _limit, _window in limits:
            try:
                _hits[key].remove(stamp)
            except ValueError:
                pass


def used(key: str, window: int) -> int:
    now = time.time()
    with _lock:
        q = _hits[key]
        while q and now - q[0] > window:
            q.popleft()
        return len(q)


def reset() -> None:
    """Tests only."""
    with _lock:
        _hits.clear()


def viewer() -> tuple[str | None, bool]:
    """(signed-in user id or None, has Career Pro). Never fails the request."""
    try:
        from account_routes import current_account_user, user_has_career_pro

        user = current_account_user(required=False)
        if not user or not user.get("id"):
            return None, False
        return str(user["id"]), bool(user_has_career_pro(str(user["id"])))
    except Exception:
        return None, False
