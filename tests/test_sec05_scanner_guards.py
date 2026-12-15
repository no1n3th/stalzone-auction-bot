"""SEC-01/SEC-05 regression tests: read-only DB scanner, fail-closed content guard, gitleaks wiring."""

from __future__ import annotations

import asyncio
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest
import yaml
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from config.settings import Settings
from database.engine import Database
from database.orm import DLQRow, MetaStateRow
from scripts import check_no_secrets_or_db as guard
from scripts import scan_db_secrets as scanner
from utils import logging_config
from utils.logging_config import refresh_secrets

TOKEN = "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"
WEBHOOK = "https://discord.com/api/webhooks/123456789/abcdef_token1234567890"
BOT_URL = f"https://api.telegram.org/bot{TOKEN}/sendMessage"
ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _restore_secret_registry() -> Iterator[None]:
    saved = list(logging_config._SECRET_REGISTRY)
    yield
    logging_config._SECRET_REGISTRY[:] = saved


def _settings(**kwargs: object) -> Settings:
    return Settings(_env_file=None, database_url="sqlite+aiosqlite:///:memory:", **kwargs)


def _init_repo(path: Path) -> Path:
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    subprocess.run(["git", "-C", str(path), "config", "core.autocrlf", "false"], check=True)
    return path


def _stage(repo: Path, name: str) -> None:
    subprocess.run(["git", "-C", str(repo), "add", name], check=True)


async def test_sec05_scan_reports_hits_readonly_and_no_mutation(tmp_path: Path) -> None:
    db_file = tmp_path / "scan.db"
    db = Database(f"sqlite+aiosqlite:///{db_file.as_posix()}", run_migrations=True)
    await db.connect()
    try:
        async with db.session(write=True) as ses:
            ses.add(
                DLQRow(channel="discord", payload="{}", last_error=f"fail {BOT_URL} and {WEBHOOK}")
            )
            ses.add(MetaStateRow(key="leak", value="scanner_secret_42"))
    finally:
        await db.close()

    refresh_secrets(_settings(client_secret="scanner_secret_42"))
    before = db_file.read_bytes()
    counts = await scanner.scan_db(db.dsn)
    assert counts["dlq"]["telegram_token"] >= 1
    assert counts["dlq"]["discord_webhook"] >= 1
    assert counts["meta_state"]["configured_secret"] >= 1
    assert db_file.read_bytes() == before

    ro_dsn = scanner._read_only_dsn(db.dsn)
    assert "mode=ro" in ro_dsn and "uri=true" in ro_dsn
    eng = create_async_engine(ro_dsn)
    try:
        with pytest.raises(Exception, match=r"readonly|attempt to write"):
            async with eng.begin() as conn:
                await conn.execute(text("INSERT INTO meta_state (key, value) VALUES ('x', 'y')"))
    finally:
        await eng.dispose()
    assert db_file.read_bytes() == before


def test_sec05_read_only_dsn_preserves_normalisation() -> None:
    assert scanner._read_only_dsn("postgresql://u:p@h/db") == "postgresql+asyncpg://u:p@h/db"
    sqlite_ro = scanner._read_only_dsn("sqlite:///data/x.db")
    assert sqlite_ro.startswith("sqlite+aiosqlite:///file:")
    assert "mode=ro" in sqlite_ro and "uri=true" in sqlite_ro
    assert scanner._read_only_dsn("sqlite+aiosqlite:///:memory:") == "sqlite+aiosqlite:///:memory:"


def test_sec05_scanner_main_exit_codes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    hit_file = tmp_path / "hit.db"
    clean_file = tmp_path / "clean.db"

    async def setup() -> None:
        for path, with_hit in ((hit_file, True), (clean_file, False)):
            db = Database(f"sqlite+aiosqlite:///{path.as_posix()}", run_migrations=True)
            await db.connect()
            try:
                if with_hit:
                    async with db.session(write=True) as ses:
                        ses.add(MetaStateRow(key="t", value=TOKEN))
            finally:
                await db.close()

    asyncio.run(setup())
    s_hit = Settings(_env_file=None, database_url=f"sqlite+aiosqlite:///{hit_file.as_posix()}")
    monkeypatch.setattr(scanner, "get_settings", lambda: s_hit)
    assert scanner.main() == 1
    out = capsys.readouterr()
    assert "telegram_token=1" in out.out
    assert TOKEN not in out.out and TOKEN not in out.err

    s_clean = Settings(_env_file=None, database_url=f"sqlite+aiosqlite:///{clean_file.as_posix()}")
    monkeypatch.setattr(scanner, "get_settings", lambda: s_clean)
    assert scanner.main() == 0


def test_sec05_existing_path_rules_unchanged() -> None:
    assert guard.check_staged_paths(["foo.bak2"]) == ["blocked db/backup file: foo.bak2"]
    assert guard.check_staged_paths([".env", "secrets/db_password.txt", ".env.example"]) == [
        "blocked secret env file: .env",
        "blocked secret file: secrets/db_password.txt",
    ]
    errs = guard.check_staged_paths(
        ["data/stalzone.db", "data/stalzone.db-wal", "foo.bak", "README.md"]
    )
    assert len(errs) == 3


def test_sec05_git_failure_fails_closed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def fake_run(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args=[], returncode=128, stdout="", stderr="fatal: nope")

    monkeypatch.setattr(guard.subprocess, "run", fake_run)
    assert guard.main() == 1
    assert "git diff --cached failed" in capsys.readouterr().err


def test_sec05_git_missing_fails_closed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def fake_run(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        raise FileNotFoundError("git not found")

    monkeypatch.setattr(guard.subprocess, "run", fake_run)
    assert guard.main() == 1
    assert "git unavailable" in capsys.readouterr().err


def test_sec05_staged_token_blocked_direct_run(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    (repo / "notes.txt").write_text(f"oops {BOT_URL}\n", encoding="utf-8")
    _stage(repo, "notes.txt")
    res = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "check_no_secrets_or_db.py")],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 1
    assert "blocked secret content (telegram_token)" in res.stderr


def test_sec05_binary_oversized_and_allowlisted_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path)
    (repo / "blob.bin").write_bytes(b"\x00\x01" + BOT_URL.encode())
    (repo / "big.txt").write_text("x" * (1024 * 1024 + 1) + BOT_URL, encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests" / "fake.txt").write_text(BOT_URL, encoding="utf-8")
    for name in ("blob.bin", "big.txt", "tests/fake.txt"):
        _stage(repo, name)
    monkeypatch.chdir(repo)
    assert guard.main() == 0


def test_sec05_assignment_line_blocked_placeholders_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _init_repo(tmp_path)
    (repo / "cfg.txt").write_text("CLIENT_SECRET=hunter2secretvalue\n", encoding="utf-8")
    _stage(repo, "cfg.txt")
    monkeypatch.chdir(repo)
    assert guard.main() == 1
    assert "blocked secret assignment (CLIENT_SECRET)" in capsys.readouterr().err

    subprocess.run(["git", "-C", str(repo), "reset", "-q"], check=True)
    (repo / "tpl.txt").write_text(
        "CLIENT_SECRET=your_client_secret\n"
        "TELEGRAM_SUBSCRIBE_SECRET=change_me_subscribe_secret\n"
        "POSTGRES_PASSWORD_FILE=/run/secrets/db_password\n"
        'client_secret: SecretStr = SecretStr("")\n',
        encoding="utf-8",
    )
    _stage(repo, "tpl.txt")
    assert guard.main() == 0


def test_sec05_gitleaks_hook_and_ci_wired() -> None:
    pc = yaml.safe_load((ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8"))
    gl = [r for r in pc["repos"] if "gitleaks" in r["repo"]]
    assert gl, "gitleaks repo missing from pre-commit config"
    assert gl[0]["rev"] == "v8.24.3"
    assert any(h["id"] == "gitleaks" for h in gl[0]["hooks"])

    ci = yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))
    steps = ci["jobs"]["quality"]["steps"]
    names = [str(s.get("name", "")) for s in steps]
    gi = next(i for i, n in enumerate(names) if "gitleaks" in n.lower())
    li = next(i for i, n in enumerate(names) if "ruff" in n.lower())
    assert gi < li, "gitleaks CI step must run before lint"
    assert ".gitleaks.toml" in steps[gi]["run"]
    assert "v8.24.3" in steps[gi]["run"]
