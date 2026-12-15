"""DB-22/DB-23 regression tests: regime-shift convergence, no insert-then-evict churn,
cheapest-only keeps cheap rows, oldest-first eviction ordering on both dialects."""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import delete, func, select
from sqlalchemy.dialects import postgresql, sqlite

from database.orm import AuctionHistoryRow
from database.repositories.history import HistoryRepository

BASE = datetime(2026, 12, 1, tzinfo=UTC)


def _row(item: str, price: float, minutes: float, q: int = 4, u: int = 0) -> dict:
    return {
        "item_id": item,
        "quality": q,
        "upgrade": u,
        "price": price,
        "created_at": BASE + timedelta(minutes=minutes),
    }


async def _prices(session, item: str) -> list[float]:
    rows = (
        await session.execute(
            select(AuctionHistoryRow.price)
            .where(AuctionHistoryRow.item_id == item)
            .order_by(AuctionHistoryRow.id.asc())
        )
    ).all()
    return [float(p) for (p,) in rows]


async def test_db22_regime_shift_zero_churn_and_convergence(session) -> None:
    repo = HistoryRepository(session, rows_per_item=50)
    # Tight cluster near 100 reproduces the old anomaly-churn bug (300 > 2.5x median).
    await repo.bulk_insert([_row("a", 100.0 + (i % 5), i) for i in range(50)])
    assert (await repo.get_price_cache("a"))[(4, 0)] == pytest.approx(102.0)

    minute = 50
    for cycle in range(5):
        batch = [_row("a", 300.0, minute + i) for i in range(10)]
        minute += 10
        ins, ev = await repo.bulk_insert_net(batch)
        # Every new-regime row survives (inserted) and only OLD rows are evicted:
        # zero insert-then-evict churn, the new regime accumulates monotonically.
        assert ins == 10
        assert ev == 10
        n300 = await session.scalar(
            select(func.count(AuctionHistoryRow.id)).where(
                AuctionHistoryRow.item_id == "a",
                AuctionHistoryRow.quality == 4,
                AuctionHistoryRow.upgrade == 0,
                AuctionHistoryRow.price == 300.0,
            )
        )
        assert int(n300 or 0) == 10 * (cycle + 1)

    assert await repo.sample_size("a", 4, 0) == 50
    assert (await repo.get_price_cache("a"))[(4, 0)] == pytest.approx(300.0)


async def test_db22_non_surviving_row_never_inserted(session) -> None:
    repo = HistoryRepository(session, rows_per_item=3)
    await repo.bulk_insert([_row("a", 100.0 + i, i) for i in range(3)])
    # An older row into a full normal-mode tier cannot survive -> never inserted.
    ins, ev = await repo.bulk_insert_net([_row("a", 50.0, -5)])
    assert (ins, ev) == (0, 0)
    assert await repo.sample_size("a", 4, 0) == 3

    # An expensive row into a full cheapest-only tier cannot survive -> never inserted.
    repo2 = HistoryRepository(session, rows_per_item=3, cheapest_only=True)
    await repo2.bulk_insert([_row("b", 10.0 + i, i) for i in range(3)])
    ins2, ev2 = await repo2.bulk_insert_net([_row("b", 999.0, 10)])
    assert (ins2, ev2) == (0, 0)
    assert await repo2.sample_size("b", 4, 0) == 3


async def test_db23_cheapest_only_keeps_cheap_evicts_expensive(session) -> None:
    repo = HistoryRepository(session, rows_per_item=3, cheapest_only=True)
    # Price 1 is a low-side outlier (median 100) but genuinely cheap: it must survive,
    # while the gross overpay 5000 and the next-most-expensive 105 are evicted.
    await repo.bulk_insert(
        [_row("a", p, i) for i, p in enumerate([1.0, 100.0, 105.0, 95.0, 5000.0])]
    )
    assert sorted(await _prices(session, "a")) == [1.0, 95.0, 100.0]


async def test_db22_eviction_order_oldest_first_pk_tiebreak(session) -> None:
    repo = HistoryRepository(session, rows_per_item=2)
    # Identical created_at -> stable primary-key tie-break evicts the lowest id first.
    await repo.bulk_insert([_row("a", 100.0 + i, 0) for i in range(3)])
    assert await _prices(session, "a") == [101.0, 102.0]


def test_db22_eviction_ordering_compiles_on_both_dialects() -> None:
    subq = (
        select(AuctionHistoryRow.id)
        .where(AuctionHistoryRow.item_id == "a")
        .order_by(AuctionHistoryRow.created_at.asc(), AuctionHistoryRow.id.asc())
        .limit(5)
    )
    for dialect in (sqlite.dialect(), postgresql.dialect()):
        sql = str(subq.compile(dialect=dialect))
        assert "ORDER BY" in sql
        assert "created_at ASC" in sql
        assert "id ASC" in sql
        assert "LIMIT" in sql


async def test_db22_filter_new_and_bulk_insert_prefilter_agree(session) -> None:
    repo = HistoryRepository(session, rows_per_item=3)
    await repo.bulk_insert([_row("a", 100.0 + i, i) for i in range(3)])
    older = [_row("a", 50.0, -5)]
    # Both pre-filters agree: the non-surviving older row is dropped, nothing churns.
    assert await repo.filter_new(older, retention_days=3650) == []
    assert await repo.bulk_insert_net(older) == (0, 0)
    assert await repo.sample_size("a", 4, 0) == 3


@pytest.mark.slow
async def test_db22_eviction_order_postgresql16() -> None:
    pg_url = os.environ.get("TEST_POSTGRES_URL", "")
    if not pg_url:
        pytest.skip("PostgreSQL 16 unavailable (set TEST_POSTGRES_URL to run PG16 eviction E2E)")
    from database.engine import Database

    db = Database(pg_url, run_migrations=True)
    await db.connect()
    try:
        async with db.session(write=True) as ses:
            await ses.execute(
                delete(AuctionHistoryRow).where(AuctionHistoryRow.item_id == "pg_ord")
            )
            repo = HistoryRepository(ses, rows_per_item=2)
            await repo.bulk_insert([_row("pg_ord", 100.0 + i, i) for i in range(4)])
            rows = (
                await ses.execute(
                    select(AuctionHistoryRow.price)
                    .where(AuctionHistoryRow.item_id == "pg_ord")
                    .order_by(AuctionHistoryRow.created_at.asc())
                )
            ).all()
            assert [float(p) for (p,) in rows] == [102.0, 103.0]
    finally:
        await db.close()
