"""DB-25: dlq.last_error redacted through the full mask_text pipeline (live registry
+ shared patterns), for both DLQ write paths, with a generous length cap."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from sqlalchemy import select

from config.settings import Settings
from database.orm import DLQRow
from database.repositories.misc import DLQRepository
from utils import logging_config
from utils.logging_config import mask_text, refresh_secrets

WEBHOOK = "https://discord.com/api/webhooks/123456789/abcdef_token1234567890"
TOKEN = "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"
BOT_URL = f"https://api.telegram.org/bot{TOKEN}/sendMessage"


@pytest.fixture(autouse=True)
def _restore_secret_registry() -> Iterator[None]:
    saved = list(logging_config._SECRET_REGISTRY)
    yield
    logging_config._SECRET_REGISTRY[:] = saved


def _settings(**kwargs: object) -> Settings:
    return Settings(_env_file=None, database_url="sqlite+aiosqlite:///:memory:", **kwargs)


async def _stored_error(session, row_id: int) -> str:
    return str(
        (await session.execute(select(DLQRow.last_error).where(DLQRow.id == row_id))).scalar_one()
    )


async def test_db25_last_error_fully_redacted_both_paths(session) -> None:
    refresh_secrets(_settings(client_secret="configured_secret_42"))
    repo = DLQRepository(session)
    row = await repo.add("discord", {"x": 1})
    err = f"transport fail {WEBHOOK} {BOT_URL} configured_secret_42"

    await repo.mark_retry(row.id, backoff_sec=0, last_error=err)
    stored = await _stored_error(session, row.id)
    assert WEBHOOK not in stored
    assert TOKEN not in stored
    assert "configured_secret_42" not in stored
    assert "***" in stored

    await repo.mark_dead(row.id, last_error=err)
    stored = await _stored_error(session, row.id)
    assert WEBHOOK not in stored
    assert TOKEN not in stored
    assert "configured_secret_42" not in stored
    assert "***" in stored


async def test_db25_new_secret_after_refresh_is_redacted(session) -> None:
    refresh_secrets(_settings(client_secret="old_secret_aaa"))
    repo = DLQRepository(session)
    row = await repo.add("discord", {})
    # Rotate to a NEW secret: proves the live registry is read, not a snapshot.
    refresh_secrets(_settings(client_secret="new_secret_bbb"))
    await repo.mark_retry(row.id, backoff_sec=0, last_error="leak new_secret_bbb here")
    stored = await _stored_error(session, row.id)
    assert "new_secret_bbb" not in stored
    assert "***" in stored


async def test_db25_oversized_error_capped_without_raising(session) -> None:
    refresh_secrets(_settings())
    repo = DLQRepository(session)
    row = await repo.add("discord", {})
    huge = "x" * 5000 + f" {WEBHOOK} {BOT_URL}"
    await repo.mark_retry(row.id, backoff_sec=0, last_error=huge)
    stored = await _stored_error(session, row.id)
    assert len(stored) <= 500
    assert WEBHOOK not in stored
    assert TOKEN not in stored


def test_db25_masking_idempotent_for_double_pass() -> None:
    refresh_secrets(_settings(client_secret="configured_secret_42"))
    err = f"{WEBHOOK} {BOT_URL} configured_secret_42"
    once = mask_text(err)
    assert mask_text(once) == once  # worker masks, then repository masks again
