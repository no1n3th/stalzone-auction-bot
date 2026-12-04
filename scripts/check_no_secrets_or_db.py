"""Pre-commit guard: block database files, backups, and >1MB artifacts in data/."""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

_BLOCKED_RE = re.compile(r"(^|/)([^/]+\.(db|db-[^/]+|sqlite|sqlite3)|.+\.bak[^/]*)$", re.I)
_MAX_DATA_BYTES = 1024 * 1024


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


def main() -> int:
    res = subprocess.run(
        ["git", "diff", "--cached", "--name-only", "--diff-filter=ACMR"],
        capture_output=True,
        text=True,
        check=False,
    )
    paths = res.stdout.splitlines() if res.returncode == 0 else sys.argv[1:]
    errors = check_staged_paths(paths)
    if errors:
        for err in errors:
            print(f"[pre-commit] {err}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
