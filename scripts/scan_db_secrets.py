"""One-off read-only DB scanner counting secret pattern hits in dlq and meta_state."""

from __future__ import annotations

import asyncio
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sqlalchemy import text  # noqa: E402
from sqlalchemy.ext.asyncio import create_async_engine  # noqa: E402

from config.settings import get_settings  # noqa: E402
from database.engine import normalize_dsn  # noqa: E402

_PATTERNS: dict[str, re.Pattern[str]] = {
    "telegram_token": re.compile(r"\b\d{8,10}:[A-Za-z0-9_-]{35}\b"),
    "discord_webhook": re.compile(
        r"https?://(?:canary\.|ptb\.)?discord(?:app)?\.com/api/webhooks/\d+/[\w-]+"
    ),
    "url_credentials": re.compile(r"[a-zA-Z][a-zA-Z0-9+.\-]*://[^:/@\s]+:[^@\s]+@"),
}


async def scan_db(async_dsn: str) -> dict[str, dict[str, int]]:
    counts: dict[str, dict[str, int]] = {
        "dlq": {k: 0 for k in _PATTERNS},
        "meta_state": {k: 0 for k in _PATTERNS},
    }
    eng = create_async_engine(normalize_dsn(async_dsn))
    try:
        async with eng.connect() as conn:
            for table, cols in (
                ("dlq", ("payload", "last_error")),
                ("meta_state", ("key", "value")),
            ):
                res = await conn.execute(text(f"SELECT {', '.join(cols)} FROM {table}"))
                for row in res.all():
                    blob = " ".join(str(v or "") for v in row)
                    for name, rx in _PATTERNS.items():
                        hits = len(rx.findall(blob))
                        if hits:
                            counts[table][name] += hits
    finally:
        await eng.dispose()
    return counts


def main() -> int:
    dsn = get_settings().database_url
    counts = asyncio.run(scan_db(dsn))
    for table, stats in counts.items():
        summary = ", ".join(f"{k}={v}" for k, v in stats.items())
        print(f"{table}: {summary}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
