"""In-memory session store for the web user area (single-process bot)."""

from __future__ import annotations

import secrets
import time

SESSION_COOKIE = "sz_session"
_TTL_SEC = 7 * 24 * 3600
_sessions: dict[str, tuple[str, float]] = {}


def create(username: str) -> str:
    _gc()
    token = secrets.token_urlsafe(32)
    _sessions[token] = (username, time.monotonic() + _TTL_SEC)
    return token


def get(token: str | None) -> str | None:
    if not token:
        return None
    entry = _sessions.get(token)
    if entry is None:
        return None
    username, expires = entry
    if time.monotonic() > expires:
        _sessions.pop(token, None)
        return None
    return username


def drop(token: str | None) -> None:
    if token:
        _sessions.pop(token, None)


def _gc() -> None:
    now = time.monotonic()
    for tok in [t for t, (_, exp) in _sessions.items() if exp < now]:
        _sessions.pop(tok, None)
