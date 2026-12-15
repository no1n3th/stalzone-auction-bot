"""Pre-commit guard: block database files, backups, >1MB artifacts in data/,
and secret CONTENT in staged text files. Fails CLOSED on git errors."""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from utils.logging_config import (  # noqa: E402
    _SENSITIVE_KEYS,
    DISCORD_WEBHOOK_RE,
    TG_TOKEN_RE,
    URL_CREDENTIALS_RE,
)

_BLOCKED_RE = re.compile(r"(^|/)([^/]+\.(db|db-[^/]+|sqlite|sqlite3)|.+\.bak[^/]*)$", re.I)
_MAX_DATA_BYTES = 1024 * 1024

_CONTENT_PATTERNS: dict[str, re.Pattern[str]] = {
    "telegram_token": TG_TOKEN_RE,
    "discord_webhook": DISCORD_WEBHOOK_RE,
    "url_credentials": URL_CREDENTIALS_RE,
}
# Settings-key assignment lines: KEY=value / "key": "value" (env, YAML, JSON, notes).
# The value must end the line (optionally followed by a comma/comment) so Python
# annotations like ``client_secret: SecretStr = SecretStr("")`` are not matched.
_ASSIGN_RE = re.compile(
    r"""(?im)^[ \t]*(?:export[ \t]+)?["']?(?P<key>[a-z_][a-z0-9_]*)["']?[ \t]*[:=][ \t]*"""
    r"""(?:"(?P<dq>[^"]*)"|'(?P<sq>[^']*)'|(?P<bare>[^\s#]+))[ \t]*,?[ \t]*(?:\#.*)?$"""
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


def _is_placeholder(value: str) -> bool:
    """True for empty values, interpolations, redaction markers and code expressions."""
    v = value.strip().rstrip(",").strip()
    if not v:
        return True
    low = v.lower()
    if low in {"none", "null", "~", "***", "str", "secretstr", "true", "false"}:
        return True
    if v.startswith(("$", "<", "[REDACTED")):
        return True
    if any(p in low for p in ("your_", "change_me", "changeme", "placeholder", "redacted", "todo")):
        return True
    # Code expressions (kwargs, constructors, attribute access) are not literal secrets.
    return "(" in v or ")" in v or v.startswith(("self.", "settings.", "os."))


def check_staged_content(paths: list[str]) -> list[str]:
    """Scan staged text CONTENT with the shared patterns + settings-key assignments.

    Mirrors the .gitleaks.toml allowlist (tests/, reports/, .env.example);
    skips binaries and files over 1MB.
    """
    errors: list[str] = []
    for raw in paths:
        norm = raw.replace("\\", "/").strip()
        if not norm or norm == ".env.example" or norm.startswith(("tests/", "reports/")):
            continue
        res = subprocess.run(["git", "show", f":{raw}"], capture_output=True, check=False)
        if res.returncode != 0:
            errors.append(f"unreadable staged file: {norm}")
            continue
        data = res.stdout
        if len(data) > _MAX_DATA_BYTES or b"\x00" in data[:8192]:
            continue
        text = data.decode("utf-8", errors="replace").replace("\r\n", "\n")
        for name, rx in _CONTENT_PATTERNS.items():
            if rx.search(text):
                errors.append(f"blocked secret content ({name}): {norm}")
        for m in _ASSIGN_RE.finditer(text):
            key = m.group("key").lower()
            # *_FILE keys reference Docker-secret paths, not inline values.
            if key.endswith("_file") or not any(s in key for s in _SENSITIVE_KEYS):
                continue
            value = m.group("dq") or m.group("sq") or m.group("bare") or ""
            if _is_placeholder(value):
                continue
            errors.append(f"blocked secret assignment ({m.group('key')}): {norm}")
            break
    return errors


def main() -> int:
    try:
        res = subprocess.run(
            ["git", "diff", "--cached", "--name-only", "--diff-filter=ACMR"],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as exc:
        print(f"[pre-commit] git unavailable: {exc}", file=sys.stderr)
        return 1
    if res.returncode != 0:
        print(
            f"[pre-commit] git diff --cached failed (rc={res.returncode}): {res.stderr.strip()}",
            file=sys.stderr,
        )
        return 1
    paths = res.stdout.splitlines()
    errors = check_staged_paths(paths) + check_staged_content(paths)
    if errors:
        for err in errors:
            print(f"[pre-commit] {err}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
