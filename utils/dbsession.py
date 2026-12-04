"""Shared DB session helpers compatible with both Database and lightweight test stubs."""

from __future__ import annotations

from typing import Any


def write_session(db: Any) -> Any:
    """Open a write-locked session (falling back to ``db.session()`` on stubs)."""
    try:
        return db.session(write=True)
    except TypeError:
        return db.session()


def read_session(db: Any) -> Any:
    """Open a read-only session without implicit commit (with stub fallback)."""
    ro = getattr(db, "session_ro", None)
    if callable(ro):
        try:
            return ro()
        except Exception:
            pass
    return db.session()
