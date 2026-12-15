"""Read-only DB scanner counting secret pattern hits in dlq and meta_state.

Counts only — never prints matched text. Rows are iterated in bounded batches.
Exit codes: 1 when any hit is found, 0 when clean (changed from always-0 so
hooks and CI can gate on the result).
"""

from __future__ import annotations

import asyncio
import re
import sys
from pathlib import Path
from urllib.parse import parse_qsl, urlencode

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sqlalchemy import text  # noqa: E402
from sqlalchemy.engine import make_url  # noqa: E402
from sqlalchemy.ext.asyncio import create_async_engine  # noqa: E402

from config.settings import get_settings  # noqa: E402
from database.engine import normalize_dsn  # noqa: E402
from utils import logging_config  # noqa: E402
from utils.logging_config import (  # noqa: E402
    DISCORD_WEBHOOK_RE,
    TG_TOKEN_RE,
    URL_CREDENTIALS_RE,
    refresh_secrets,
)

_PATTERNS: dict[str, re.Pattern[str]] = {
    "telegram_token": TG_TOKEN_RE,
    "discord_webhook": DISCORD_WEBHOOK_RE,
    "url_credentials": URL_CREDENTIALS_RE,
}
_CONFIGURED_KEY = "configured_secret"
_BATCH_SIZE = 500


def _read_only_dsn(async_dsn: str) -> str:
    """SQLite: rewrite to a ``file:...?mode=ro`` URI, preserving DSN normalisation.

    Other dialects are returned normalised; PostgreSQL read-only enforcement is
    done per-connection via ``SET TRANSACTION READ ONLY``.
    """
    dsn = normalize_dsn(async_dsn)
    url = make_url(dsn)
    if url.get_backend_name() != "sqlite":
        return dsn
    db = url.database or ""
    if not db or db == ":memory:":
        return dsn
    params = dict(url.query)
    if db.startswith("file:"):
        base, _, qs = db.partition("?")
        params.update(parse_qsl(qs))
    else:
        p = Path(db)
        base = p.as_uri() if p.is_absolute() else f"file:{db}"
    params.update(mode="ro", uri="true")
    return f"sqlite+aiosqlite:///{base}?{urlencode(params)}"


async def scan_db(async_dsn: str) -> dict[str, dict[str, int]]:
    """Count secret pattern hits and configured-secret values per table (read-only)."""
    keys = [*_PATTERNS, _CONFIGURED_KEY]
    counts: dict[str, dict[str, int]] = {
        "dlq": {k: 0 for k in keys},
        "meta_state": {k: 0 for k in keys},
    }
    secret_values = [s for s in logging_config._SECRET_REGISTRY if s]
    eng = create_async_engine(_read_only_dsn(async_dsn))
    try:
        async with eng.connect() as conn:
            if eng.dialect.name == "postgresql":
                await conn.execute(text("SET TRANSACTION READ ONLY"))
            for table, cols, pk in (
                ("dlq", ("payload", "last_error"), "id"),
                ("meta_state", ("key", "value"), "key"),
            ):
                last: int | str = 0 if pk == "id" else ""
                while True:
                    res = await conn.execute(
                        text(
                            f"SELECT {pk}, {', '.join(cols)} FROM {table} "
                            f"WHERE {pk} > :last ORDER BY {pk} LIMIT :lim"
                        ),
                        {"last": last, "lim": _BATCH_SIZE},
                    )
                    rows = res.all()
                    if not rows:
                        break
                    for row in rows:
                        last = row[0]
                        blob = " ".join(str(v or "") for v in row[1:])
                        for name, rx in _PATTERNS.items():
                            counts[table][name] += len(rx.findall(blob))
                        for secret in secret_values:
                            counts[table][_CONFIGURED_KEY] += blob.count(secret)
                    if len(rows) < _BATCH_SIZE:
                        break
    finally:
        await eng.dispose()
    return counts


def main() -> int:
    settings = get_settings()
    refresh_secrets(settings)
    counts = asyncio.run(scan_db(settings.database_url))
    total = 0
    for table, stats in counts.items():
        summary = ", ".join(f"{k}={v}" for k, v in stats.items())
        print(f"{table}: {summary}")
        total += sum(stats.values())
    if total:
        print(f"secret hits found: {total}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
