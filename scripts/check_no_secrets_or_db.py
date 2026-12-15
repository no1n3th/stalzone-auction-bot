"""Pre-commit guard: block database files, backups, oversized artifacts and secrets.

SEC-05: the git invocation fails CLOSED (non-zero on any git error instead of a
silent empty argv), and staged text CONTENT is additionally scanned with the
shared ``utils.logging_config`` patterns plus settings-key assignment lines.
Binary and oversized files are skipped for the content pass.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

from utils.logging_config import (
    DISCORD_WEBHOOK_RE,
    TG_TOKEN_RE,
    URL_CREDENTIALS_RE,
    get_secrets,
)

_BLOCKED_RE = re.compile(r"(^|/)([^/]+\.(db|db-[^/]+|sqlite|sqlite3)|.+\.bak[^/]*)$", re.I)
_MAX_DATA_BYTES = 1024 * 1024
#: Files larger than this are never read for the content scan (skip, not fail).
_MAX_SCAN_BYTES = 1024 * 1024

#: Settings-key assignment lines such as ``client_secret = "..."`` or
#: ``DB_PASSWORD='...'`` -- value intentionally captured but NEVER printed.
_ASSIGNMENT_RE = re.compile(
    r"(?im)^[ \t]*(?:[A-Za-z_][A-Za-z0-9_.]*_)?(?:client_secret|bot_token|webhook_url|"
    r"subscribe_secret|(?:db|database|proxy)_?password|api_?key)\w*"
    r"[ \t]*(?:[:=]|=>)[ \t]*[\"'][^\"']{6,}[\"']"
)


def check_staged_paths(paths: list[str]) -> list[str]:
    errors: list[str] = []
    for raw in paths:
        norm = raw.replace("\\", "/").strip()
        if not norm:
            continue
        base = norm.rsplit("/", 1)[-1]
        if (base == ".env" or base.startswith(".env.")) and base != ".env.example":
            errors.append(f"blocked secret env file: {norm}")
            continue
        if norm.startswith("secrets/") or "/secrets/" in norm:
            errors.append(f"blocked secret file: {norm}")
            continue
        if _BLOCKED_RE.search(norm):
            errors.append(f"blocked db/backup file: {norm}")
            continue
        if norm.startswith("data/"):
            p = Path(norm)
            if p.is_file() and p.stat().st_size > _MAX_DATA_BYTES:
                errors.append(f"blocked oversized file in data/ (>1MB): {norm}")
    return errors


def _is_probably_binary(blob: bytes) -> bool:
    return b"\x00" in blob[:8192]


def check_staged_content(paths: list[str]) -> list[str]:
    """Scan staged text files for secret patterns / assignments (counts + paths only)."""
    errors: list[str] = []
    secrets = [s for s in get_secrets() if len(s) >= 6]
    for raw in paths:
        norm = raw.replace("\\", "/").strip()
        if not norm:
            continue
        p = Path(norm)
        if not p.is_file():
            continue
        try:
            if p.stat().st_size > _MAX_SCAN_BYTES:
                continue  # oversized: skip the content pass
            blob = p.read_bytes()
        except OSError:
            continue
        if _is_probably_binary(blob):
            continue  # binary: skip the content pass
        try:
            text_data = blob.decode("utf-8")
        except UnicodeDecodeError:
            continue
        checks = (
            ("telegram token pattern", TG_TOKEN_RE),
            ("discord webhook pattern", DISCORD_WEBHOOK_RE),
            ("url credentials pattern", URL_CREDENTIALS_RE),
        )
        for label, rx in checks:
            hits = len(rx.findall(text_data))
            if hits:
                errors.append(f"blocked secret in staged content: {norm} ({label} x{hits})")
        assigns = len(_ASSIGNMENT_RE.findall(text_data))
        if assigns:
            errors.append(
                f"blocked settings-key secret assignment: {norm} ({assigns} line(s))"
            )
        for secret in secrets:
            if secret in text_data:
                errors.append(f"blocked configured secret value in staged content: {norm}")
                break
    return errors


def _git_staged_paths() -> list[str] | None:
    """Return staged paths, or None when git itself failed (fail CLOSED)."""
    res = subprocess.run(
        ["git", "diff", "--cached", "--name-only", "--diff-filter=ACMR"],
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0:
        print(
            f"[pre-commit] git diff --cached failed rc={res.returncode}: {res.stderr.strip()}",
            file=sys.stderr,
        )
        return None
    return res.stdout.splitlines()


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    paths = _git_staged_paths()
    if paths is None:
        # SEC-05: previously fell back to an empty argv and passed silently.
        # On git failure we only trust explicit hook filenames; without them
        # the guard cannot do its job -> fail closed.
        if not args:
            print("[pre-commit] refusing to run without git and without filenames", file=sys.stderr)
            return 2
        paths = args
    elif not paths and args:
        paths = args
    errors = check_staged_paths(paths) + check_staged_content(paths)
    if errors:
        for err in errors:
            print(f"[pre-commit] {err}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
