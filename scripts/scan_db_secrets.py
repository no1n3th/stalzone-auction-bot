"""One-off read-only DB scanner counting secret pattern hits in dlq and meta_state.

SEC-01: patterns are imported from ``utils.logging_config`` (never redefined).
SEC-05: access is strictly read-only, rows stream in bounded batches, matched
text is never printed (counts only) and the process exits NON-ZERO when any hit
is found.  Exit codes: 0 = clean, 1 = at least one hit, 2 = scanner error.
"""

from __future__ import annotations

import asyncio
import re
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sqlalchemy import text  # noqa: E402
from sqlalchemy.engine import make_url  # noqa: E402
from sqlalchemy.ext.asyncio import create_async_engine  # noqa: E402

from config.settings import get_settings  # noqa: E402
from database.engine import normalize_dsn  # noqa: E402
from utils.logging_config import (  # noqa: E402
    DISCORD_WEBHOOK_RE,
    TG_TOKEN_RE,
    URL_CREDENTIALS_RE,
    refresh_secrets,
)

#: Shared patterns from utils.logging_config (SEC-01) — keys kept stable for
#: consumers/tests; a fourth key counts configured secret VALUES from the live
#: registry instead of a regex.  Counts only, never matched text.
_PATTERNS: dict[str, re.Pattern[str]] = {
    "telegram_token": TG_TOKEN_RE,
    "discord_webhook": DISCORD_WEBHOOK_RE,
    "url_credentials": URL_CREDENTIALS_RE,
}

#: Rows fetched per round-trip so a multi-MB dlq never loads fully into memory.
_BATCH = 500


def _readonly_dsn(dsn: str) -> str:
    """Return a DSN that cannot write to the database.

    SQLite: convert the (already normalised) async URI into a ``mode=ro`` file
    URI, preserving ``normalize_dsn`` output; ``:memory:``/URI forms are left
    untouched.  PostgreSQL stays as-is -- read-only is enforced per transaction
    with ``SET TRANSACTION READ ONLY`` before any SELECT runs.
    """
    url = make_url(normalize_dsn(dsn))
    if url.get_backend_name() != "sqlite":
        return url.render_as_string(hide_password=False)
    db = url.database or ""
    if not db or db == ":memory:" or db.startswith("file:"):
        return url.render_as_string(hide_password=False)
    ro = f"file:{Path(db).as_posix()}?mode=ro"
    return url.set(database=ro).render_as_string(hide_password=False)


async def _iter_batches(conn: Any, sql: str) -> AsyncIterator[list[Any]]:
    result = await conn.stream(text(sql))
    while True:
        rows = await result.fetchmany(_BATCH)
        if not rows:
            break
        yield list(rows)


async def scan_db(async_dsn: str, secrets: list[str] | None = None) -> dict[str, dict[str, int]]:
    """Scan dlq/meta_state text columns for leaked secrets (read-only).

    Returns per-table hit counts only; no matched content ever leaves here.
    """
    counts: dict[str, dict[str, int]] = {
        "dlq": {k: 0 for k in (*_PATTERNS, "configured_secret")},
        "meta_state": {k: 0 for k in (*_PATTERNS, "configured_secret")},
    }
    known = [s for s in (secrets if secrets is not None else []) if len(s) >= 6]
    eng = create_async_engine(_readonly_dsn(async_dsn))
    try:
        async with eng.connect() as conn:
            if conn.dialect.name == "postgresql":
                await conn.execute(text("SET TRANSACTION READ ONLY"))
            for table, cols in (
                ("dlq", ("payload", "last_error")),
                ("meta_state", ("key", "value")),
            ):
                try:
                    async for rows in _iter_batches(
                        conn, f"SELECT {', '.join(cols)} FROM {table}"
                    ):
                        for row in rows:
                            blob = " ".join(str(v or "") for v in row)
                            for name, rx in _PATTERNS.items():
                                hits = len(rx.findall(blob))
                                if hits:
                                    counts[table][name] += hits
                            for secret in known:
                                hits = blob.count(secret)
                                if hits:
                                    counts[table]["configured_secret"] += hits
                except Exception as exc:
                    print(f"{table}: scan failed ({type(exc).__name__})", file=sys.stderr)
                    raise
    finally:
        await eng.dispose()
    return counts


def main() -> int:
    settings = get_settings()
    secrets = refresh_secrets(settings)
    counts = asyncio.run(scan_db(settings.database_url, secrets))
    total = 0
    for table, stats in counts.items():
        summary = ", ".join(f"{k}={v}" for k, v in stats.items())
        print(f"{table}: {summary}")
        total += sum(stats.values())
    # SEC-05 exit-code change: non-zero whenever any hit exists (was always 0).
    return 1 if total else 0


if __name__ == "__main__":
    raise SystemExit(main())
