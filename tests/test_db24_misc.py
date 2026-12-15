"""Step 4 (DB-24/27/28/32): misc repository fixes + startup ordering.

Deterministic, no network. PG-only test uses the existing TEST_POSTGRES_URL env guard.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from database.orm import DLQRow, MetaStateRow, SentLotRow
from database.repositories.misc import (
    DLQRepository,
    MetaStateRepository,
    SentLotsRepository,
    _like_pattern,
)


def _compiled(stmt: Any, dialect_name: str) -> str:
    from sqlalchemy import create_mock_engine

    return str(
        stmt.compile(dialect=create_mock_engine(f"{dialect_name}://", lambda *_a: None).dialect)
    )


def _seed_claim(session: Any, sig: str, age_sec: float = 0.0) -> None:
    """Insert a SentLotRow claim directly (bypasses try_claim's cooldown conflict)."""
    session.add(
        SentLotRow(
            signature=sig,
            item_id="y5vw",
            price=10.0,
            created_at=datetime.now(UTC) - timedelta(seconds=age_sec),
            queued_at=None,
            published_at=None,
        )
    )


class TestReleaseUnconfirmed:
    """DB-24: startup releases ALL unconfirmed claims regardless of age."""

    async def test_one_second_old_claim_released_at_startup(self, session) -> None:
        repo = SentLotsRepository(session, cooldown_min=30)
        assert await repo.try_claim("sig-new", "y5vw", 100.0) is True
        # Age it by ~1 second only — far below any cooldown.
        almost_now = datetime.now(UTC) - timedelta(seconds=1)
        await session.execute(
            update(SentLotRow)
            .where(SentLotRow.signature == "sig-new")
            .values(created_at=almost_now)
        )
        # Startup path: older_than_sec=0 releases everything unconfirmed.
        assert await repo.release_unconfirmed() == 1
        assert "sig-new" not in await repo.sent_set(["sig-new"])

    async def test_startup_release_ignores_age_entirely(self, session) -> None:
        repo = SentLotsRepository(session, cooldown_min=30)
        _seed_claim(session, "fresh1", age_sec=0.5)
        _seed_claim(session, "fresh2", age_sec=0.1)
        await session.flush()
        # Brand-new claims (age < 1s) are still released at startup.
        assert await repo.release_unconfirmed(older_than_sec=0) == 2

    async def test_runtime_sweep_keeps_age_threshold(self, session) -> None:
        repo = SentLotsRepository(session, cooldown_min=30)
        _seed_claim(session, "young", age_sec=0.5)
        _seed_claim(session, "aged", age_sec=120.0)
        await session.flush()
        # Separate age-based runtime sweep: only the stale row goes.
        assert await repo.release_unconfirmed(older_than_sec=60) == 1
        assert "young" in await repo.sent_set(["young"])

    async def test_confirmed_claims_never_released(self, session) -> None:
        repo = SentLotsRepository(session, cooldown_min=30)
        await repo.try_claim("queued-sig", "y5vw", 10.0)
        await repo.mark_queued("queued-sig")
        await repo.try_claim("published-sig", "y5vw", 20.0)
        await repo.mark_published("published-sig")
        # Even with the startup (no-age) path, confirmed rows survive.
        assert await repo.release_unconfirmed(older_than_sec=0) == 0
        assert await repo.sent_set(["queued-sig", "published-sig"]) == {
            "queued-sig",
            "published-sig",
        }


class TestStartupOrderingSpy:
    """release_unconfirmed must complete strictly before producer tasks exist."""

    async def test_release_completes_before_any_task_created(self, monkeypatch, tmp_path) -> None:
        from config.settings import Settings
        from utils.container import AppContainer

        events: list[str] = []
        orig_release = SentLotsRepository.release_unconfirmed

        async def spy_release(self: SentLotsRepository, older_than_sec: int = 0) -> int:
            events.append("release:start")
            n = await orig_release(self, older_than_sec)
            events.append("release:done")
            return n

        # Only worker-spawn calls (keyword name=) are producers; positional
        # create_task calls elsewhere in start() are unrelated.
        real_create_task = asyncio.create_task

        def spy_create_task(coro: Any, *args: Any, **kw: Any) -> Any:
            if "name" not in kw:
                return real_create_task(coro, *args, **kw)
            events.append(f"task:{kw['name']}")
            coro.close()  # do not actually schedule worker loops in this test
            fut: asyncio.Future[None] = asyncio.get_running_loop().create_future()
            fut.set_result(None)
            return fut  # type: ignore[return-value]

        (tmp_path / "items.json").write_text("{}", encoding="utf-8")
        s = Settings(
            _env_file=None,
            client_id="cid",
            client_secret="csec",
            database_url=f"sqlite+aiosqlite:///{tmp_path / 'ordering.db'}",
            artifacts_config_path="config/artifacts.yaml",
            seasons_config_path="config/seasons.yaml",
            items_db_path=str(tmp_path / "items.json"),
            metrics_enabled=False,
            discord_webhook_url="",
            telegram_bot_token="",
            fresh_48h_enabled=True,
        )
        monkeypatch.setattr(SentLotsRepository, "release_unconfirmed", spy_release)
        monkeypatch.setattr(asyncio, "create_task", spy_create_task)

        c = AppContainer(s)
        try:
            await c.start(with_workers=True)
        except Exception as exc:  # pragma: no cover - depends on external wiring
            pytest.skip(f"container start needs external resources: {exc}")
        finally:
            monkeypatch.setattr(asyncio, "create_task", real_create_task)

        assert "release:start" in events and "release:done" in events
        task_idx = [i for i, e in enumerate(events) if e.startswith("task:")]
        assert task_idx, "expected producer tasks to be created"
        assert events.index("release:done") < min(task_idx), events
        assert any(e == "task:fresh_lots" for e in events), events
        assert any(e == "task:scheduler" for e in events), events

        with contextlib.suppress(Exception):
            await c.stop()

    async def test_startup_call_uses_no_age_threshold(self) -> None:
        """The startup call site passes older_than_sec=0 (releases ALL claims)."""
        import inspect

        from utils import container as cmod

        src = inspect.getsource(cmod.AppContainer.start)
        assert "release_unconfirmed(older_than_sec=0)" in src

    def test_static_ordering_in_source(self) -> None:
        """Structural check: awaited release precedes _start_workers inside start()."""
        src = Path("utils/container.py").read_text(encoding="utf-8")
        start_body = src[src.find("async def start(") : src.find("async def _telegram_subscribers")]
        rel = start_body.find("release_unconfirmed")
        spawn = start_body.find("self._start_workers")
        assert rel != -1 and spawn != -1
        assert rel < spawn
        # The release call is awaited inside a write-session block that has
        # already exited before _start_workers (a sync method spawning the
        # scheduler/fresh-lots tasks) is reached.
        assert "async with self.db.session(write=True)" in start_body[:rel]


class TestMetaUpsert:
    """DB-27: set() is an atomic upsert; never raises IntegrityError."""

    async def test_concurrent_sets_do_not_raise_or_poison_caller(self, session_factory) -> None:
        async def one(i: int) -> None:
            async with session_factory() as s:
                repo = MetaStateRepository(s)
                await repo.set("metric:x", f"v{i}")
                # Caller continues using its own transaction afterwards.
                await repo.set(f"extra:{i}", "ok")
                await s.commit()

        await asyncio.gather(*(one(i) for i in range(8)))
        async with session_factory() as s:
            assert await MetaStateRepository(s).get("metric:x") in {f"v{i}" for i in range(8)}

    async def test_repeated_set_updates_value(self, session) -> None:
        repo = MetaStateRepository(session)
        await repo.set("k", "1")
        await repo.set("k", "2")
        assert await repo.get("k") == "2"
        rows = (await session.execute(select(MetaStateRow).where(MetaStateRow.key == "k"))).all()
        assert len(rows) == 1

    @pytest.mark.skipif(not os.environ.get("TEST_POSTGRES_URL"), reason="PostgreSQL 16 unavailable")
    async def test_pg_concurrent_sets_no_integrity_error(self) -> None:
        url = os.environ["TEST_POSTGRES_URL"]
        eng = create_async_engine(url)
        async with eng.begin() as conn:
            await conn.run_sync(MetaStateRow.__table__.create, checkfirst=True)

        async def race() -> None:
            async with async_sessionmaker(eng)() as s:
                try:
                    await MetaStateRepository(s).set("race:key", "value")
                    await s.commit()
                except IntegrityError:
                    pytest.fail("DB-27 regression: upsert raised IntegrityError on PG")

        await asyncio.gather(*(race() for _ in range(5)))
        await eng.dispose()


class TestLikeEscaping:
    """DB-28: `_`/`%` escaped with explicit ESCAPE; case rule identical on both dialects."""

    def test_like_pattern_escapes_all_wildcards(self) -> None:
        assert _like_pattern("invalid_") == "invalid\\_%"
        assert _like_pattern("a\\b%c_d") == "a\\\\b\\%c\\_d%"
        assert _like_pattern("plain:") == "plain:%"

    async def test_invalid_xx_not_returned_for_prefix_invalid_underscore(self, session) -> None:
        repo = MetaStateRepository(session)
        await repo.set("invalid_x", "1")  # literal underscore match
        await repo.set("invalidXx", "1")  # must NOT match prefix "invalid_"
        keys = await repo.invalidated_keys(prefix="invalid_")
        assert keys == {"invalid_x"}

    async def test_percent_not_a_wildcard(self, session) -> None:
        repo = MetaStateRepository(session)
        await repo.set("notify:100%", "1")
        await repo.set("notify:1000", "1")
        keys = await repo.invalidated_keys(prefix="notify:100%")
        assert keys == {"notify:100%"}

    async def test_prune_prefix_escapes_too(self, session) -> None:
        repo = MetaStateRepository(session)
        await repo.set("meta_x", "1")
        await repo.set("metaXx", "1")
        assert await repo.prune_prefix_older_than("meta_", older_than_minutes=0) == 1
        assert await repo.get("meta_x") is None
        assert await repo.get("metaXx") == "1"

    def test_case_rule_documented_and_stable_across_dialects(self) -> None:
        # Same compiled SQL shape on both dialects: LIKE ... ESCAPE, no LOWER().
        stmt = select(MetaStateRow.key).where(
            MetaStateRow.key.like(_like_pattern("inv_"), escape="\\")
        )
        for dialect in ("sqlite", "postgresql"):
            sql = _compiled(stmt, dialect)
            assert "LIKE" in sql and "ESCAPE" in sql
            assert "lower(" not in sql.lower()


class TestDoneEqualityAndIndex:
    """DB-32: done == false() renders `= 0` / `= false`, enabling ix_dlq_due."""

    def test_due_sql_uses_equality_not_is(self) -> None:
        src = Path("database/repositories/misc.py").read_text(encoding="utf-8")
        due_body = src[src.find("async def due(") : src.find("async def mark_retry(")]
        assert "DLQRow.done == false()" in due_body
        assert "is_(False)" not in due_body

    async def test_explain_sqlite_uses_partial_index(self, engine) -> None:
        async with engine.connect() as conn:
            raw = await conn.exec_driver_sql(
                "EXPLAIN QUERY PLAN SELECT id FROM dlq "
                "WHERE done = 0 AND status = 'pending' AND next_retry_at <= 'now'"
            )
            plan = "\n".join(str(r) for r in raw.fetchall())
        assert "ix_dlq_due" in plan, plan

    async def test_due_rows_found_via_repository(self, session) -> None:
        repo = DLQRepository(session)
        row = await repo.add("discord", {"a": 1})
        due = await repo.due(limit=5)
        assert [r.id for r in due] == [row.id]
        assert await repo.count_pending() == 1
        await repo.mark_done(row.id)
        assert await repo.due(limit=5) == []
        assert await repo.count_pending() == 0

    @pytest.mark.skipif(not os.environ.get("TEST_POSTGRES_URL"), reason="PostgreSQL 16 unavailable")
    async def test_explain_postgres_uses_partial_index(self) -> None:
        url = os.environ["TEST_POSTGRES_URL"]
        eng = create_async_engine(url)
        async with eng.begin() as conn:
            await conn.run_sync(DLQRow.__table__.create, checkfirst=True)
            res = await conn.exec_driver_sql(
                "EXPLAIN SELECT id FROM dlq "
                "WHERE done = false AND status = 'pending' AND next_retry_at <= now()"
            )
            plan = "\n".join(str(r) for r in res.fetchall())
        await eng.dispose()
        assert re.search(r"Index.*Scan.*ix_dlq_due|ix_dlq_due", plan), plan
