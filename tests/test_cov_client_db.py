"""High-coverage tests for api/client.py, database/engine.py, and scanner/workers.py."""

from __future__ import annotations

import io
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from api.client import (
    PermanentApiError,
    StalzoneClient,
    _fallback_artefact_icon_url,
    _parse_retry_after,
    cgroup_memory_limit_bytes,
    cgroup_memory_usage_bytes,
    get_icon_url,
)
from config.settings import Settings
from database.engine import Database, normalize_dsn


def test_api_client_helpers_and_zip(tmp_path: Path) -> None:
    assert _parse_retry_after("bad") == 1.0
    assert _parse_retry_after("999") == 30.0
    assert get_icon_url("y5vw", "artefact/thermal").endswith(
        "global/icons/artefact/thermal/y5vw.png"
    )
    assert "biochemical" in _fallback_artefact_icon_url("y5vw", "artefact/biochemical")

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "repo-main/ru/items/artefact/thermal/rn1z.json",
            '{"name": {"lines": {"ru": ["Опал"]}}}',
        )
        zf.writestr("repo-main/ru/items/artefact/thermal/broken.json", "{bad json")
    db: dict = {}
    cnt = StalzoneClient._build_items_from_zip(
        buf.getvalue(), db, {"rn1z": "global/icons/artefact/thermal/rn1z.png"}
    )
    assert cnt == 1
    assert db["rn1z"]["name"] == "Опал"
    assert StalzoneClient._build_items_from_zip(b"not-zip", {}) == 0

    with patch.object(Path, "read_text", side_effect=OSError("no cgroup")):
        assert cgroup_memory_limit_bytes() is None
        assert cgroup_memory_usage_bytes() is None


async def test_api_client_permanent_error_and_304(tmp_path: Path) -> None:
    s = Settings(
        _env_file=None,
        database_url="sqlite+aiosqlite:///:memory:",
        client_id="i",
        client_secret="s",
    )

    class FakeResp:
        def __init__(self, status: int, headers: dict | None = None):
            self.status = status
            self.headers = headers or {}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    sess = SimpleNamespace(get=MagicMock(return_value=FakeResp(404)))
    c = StalzoneClient(s, sess)  # type: ignore[arg-type]
    with pytest.raises(PermanentApiError):
        await c.get_lots("y5vw")

    etag_file = tmp_path / "items_db_sha.etag"
    etag_file.write_text("etag-1", encoding="utf-8")
    sess304 = SimpleNamespace(get=MagicMock(return_value=FakeResp(304)))
    c304 = StalzoneClient(s, sess304)  # type: ignore[arg-type]
    cnt, new_ids = await c304.sync_items_db(tmp_path / "items.json", tmp_path / "items_db_sha.json")
    assert (cnt, new_ids) == (0, [])


async def test_engine_normalize_and_pg_advisory_lock() -> None:
    assert normalize_dsn("postgres://u:p@h/db").startswith("postgresql+asyncpg://")
    assert normalize_dsn("postgresql://u:p@h/db").startswith("postgresql+asyncpg://")
    assert normalize_dsn("sqlite:///a.db").startswith("sqlite+aiosqlite://")

    db = Database("postgresql+asyncpg://u:p@h/db", run_migrations=True)
    exec_sql: list[str] = []

    captured_kwargs: dict = {}

    class FakeConn:
        async def execute(self, stmt, *_a, **_kw):
            exec_sql.append(str(stmt))

        async def scalar(self, stmt, *_a, **_kw):
            s = str(stmt)
            exec_sql.append(s)
            if "pg_try_advisory_lock" in s:
                return True
            if "SHOW statement_timeout" in s:
                return "0"
            return None

        async def commit(self):
            pass

        async def run_sync(self, fn):
            name = getattr(fn, "__name__", "")
            if name == "check_history_constraints":
                return {}  # preflight: no violations
            if name == "_current_revisions":
                return set()  # fresh DB -> not at head -> proceed
            return "016_sent_lots_published"

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    fake_eng = SimpleNamespace(connect=lambda: FakeConn(), dispose=AsyncMock())

    def _fake_create(_dsn, **kw):
        captured_kwargs.update(kw)
        return fake_eng

    with (
        patch("database.engine.create_async_engine", side_effect=_fake_create),
        patch("database.migrate.create_async_engine", return_value=fake_eng),
        patch.object(Database, "_run_migrations") as run_mig,
    ):
        await db.connect()
        assert run_mig.called
        assert captured_kwargs["connect_args"]["server_settings"]["statement_timeout"] == "30000"
        # DB-31: advisory lock acquired via a bounded try-lock loop, then released.
        assert any("pg_try_advisory_lock" in q for q in exec_sql)
        assert any("statement_timeout = 0" in q for q in exec_sql)
        assert any("pg_advisory_unlock" in q for q in exec_sql)
        # statement_timeout is set AND restored on the holder connection.
        assert sum("SET statement_timeout" in q for q in exec_sql) >= 2
        await db.close()
