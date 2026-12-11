"""Ring buffer history: FIFO cap, cheapest-only, isolation, windows, rollup, prune."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from database.orm import AuctionHistoryRow
from database.repositories.history import HistoryRepository


async def _fill(repo: HistoryRepository, item="a", q=4, u=0, prices=None, start=None):
    start = start or datetime.now(UTC)
    for i, price in enumerate(prices or []):
        await repo.add_sale(item, q, u, price, created_at=start + timedelta(minutes=i))


class TestRingBuffer:
    async def test_fifo_eviction(self, session):
        repo = HistoryRepository(session, rows_per_item=3)
        await _fill(repo, prices=[10, 20, 30, 40, 50])
        avg = (await repo.get_price_cache("a"))[(4, 0)]
        assert avg == pytest.approx(40.0)  # kept 30, 40, 50

    async def test_anomaly_evicted_before_oldest(self, session):
        """Регресс: при переполнении буфера сначала вытесняются аномалии
        (> 2.5 x медианы или < 0.25 x медианы), и только потом старые."""
        from sqlalchemy import select

        from database.orm import AuctionHistoryRow

        repo = HistoryRepository(session, rows_per_item=3)
        # at the overflow moment median([100, 105, 95, 5_000_000]) = 102.5 ->
        # bounds [25.6, 256.3]: the 5M overpay is a gross anomaly and must die
        # FIRST, while the oldest honest row (100) survives despite FIFO order
        await _fill(repo, prices=[100, 105, 95, 5_000_000])
        rows = (
            await repo.session.execute(
                select(AuctionHistoryRow.price).where(AuctionHistoryRow.item_id == "a")
            )
        ).all()
        kept = sorted(float(p) for (p,) in rows)
        assert kept == [95.0, 100.0, 105.0]  # anomaly died, oldest survived
        # and the surviving average is clean junk-free money
        assert (await repo.get_price_cache("a"))[(4, 0)] == pytest.approx(100.0)

    async def test_low_anomaly_evicted_too(self, session):
        repo = HistoryRepository(session, rows_per_item=3)
        # median([1000, 1050, 980, 1]) = 1000 -> lower bound 250: price 1 is
        # junk (< 0.25 x median) and gets evicted before the oldest row 1000
        await _fill(repo, prices=[1000, 1050, 980, 1])
        from sqlalchemy import select

        from database.orm import AuctionHistoryRow

        rows = (
            await repo.session.execute(
                select(AuctionHistoryRow.price).where(AuctionHistoryRow.item_id == "a")
            )
        ).all()
        assert sorted(float(p) for (p,) in rows) == [980.0, 1000.0, 1050.0]

    async def test_ring_buffer_capacity_is_500(self, session):
        repo = HistoryRepository(session)  # default rows_per_item == 500
        assert repo.rows_per_item == 500
        await _fill(repo, prices=list(range(1000, 1510)))  # 510 honest sales
        assert await repo.sample_size("a", 4, 0) == 500
        # FIFO tail survives: the last 500 prices (1010..1509)
        rows = (
            await repo.session.execute(
                select(AuctionHistoryRow.price).where(AuctionHistoryRow.item_id == "a")
            )
        ).all()
        prices = sorted(float(p) for (p,) in rows)
        assert prices[0] == 1010.0 and prices[-1] == 1509.0

    async def test_cheapest_only_mode(self, session):
        repo = HistoryRepository(session, rows_per_item=3, cheapest_only=True)
        await _fill(repo, prices=[10, 20, 30, 40, 50])
        avg = (await repo.get_price_cache("a"))[(4, 0)]
        assert avg == pytest.approx(20.0)  # kept 10, 20, 30

    async def test_isolation_between_groups(self, session):
        repo = HistoryRepository(session, rows_per_item=2)
        await _fill(repo, item="a", q=4, u=0, prices=[1, 2, 3])
        await _fill(repo, item="a", q=4, u=15, prices=[100, 200])
        await _fill(repo, item="b", q=4, u=0, prices=[7, 8, 9])
        assert (await repo.get_price_cache("a"))[(4, 0)] == pytest.approx(2.5)
        assert (await repo.get_price_cache("a"))[(4, 15)] == pytest.approx(150.0)
        assert (await repo.get_price_cache("b"))[(4, 0)] == pytest.approx(8.5)

    async def test_amount_normalization(self, session):
        repo = HistoryRepository(session)
        # amount normalization happens on write (amount <= 0 -> 1); verify it
        # directly in the stored rows so the assertion is independent of the
        # robust-average outlier clipping applied by get_avg().
        await repo.add_sale("a", 4, 0, 100.0, amount=3)
        await repo.add_sale("a", 4, 0, 200.0, amount=1)
        await repo.add_sale("a", 4, 0, 105.0, amount=0)
        await repo.add_sale("a", 4, 0, 95.0, amount=-2)
        rows = (
            await repo.session.execute(
                select(AuctionHistoryRow.price, AuctionHistoryRow.amount)
                .where(AuctionHistoryRow.item_id == "a")
                .order_by(AuctionHistoryRow.id.asc())
            )
        ).all()
        assert [int(a) for _, a in rows] == [3, 1]
        # get_avg stays outlier-resistant: 200 lies outside the Tukey fence
        # [Q1-1.5*IQR, Q3+1.5*IQR] = [77.5, 187.5] and must be clipped,
        # 2 valid rows (100, 200) -> median = 150.0.
        assert (await repo.get_price_cache("a"))[(4, 0)] == pytest.approx(150.0)

    async def test_overpay_outlier_clipped(self, session):
        """Live bug: one 50M overpay among ~100k sales poisoned the average
        (Магма +0 avg 5.4M -> +5000 % fake profit). Must be clipped."""
        repo = HistoryRepository(session)
        for price in (100_000.0, 105_000.0, 98_000.0, 102_000.0, 50_000_000.0):
            await repo.add_sale("magma", 4, 0, price)
        avg = (await repo.get_price_cache("magma", monotonic_min_samples=0))[(4, 0)]
        assert avg is not None and avg < 200_000.0
        cache = await repo.get_price_cache("magma", monotonic_min_samples=0)
        assert cache[(4, 0)] < 200_000.0

    async def test_two_three_rows_use_median(self, session):
        repo = HistoryRepository(session)
        await repo.add_sale("b", 4, 0, 100.0)
        await repo.add_sale("b", 4, 0, 900.0)
        # 2-row group: the >2.5x anomaly (900 vs lower median 100) is clipped
        # FIRST, leaving the honest price 100 — junk never sets the baseline.
        assert (await repo.get_price_cache("b"))[(4, 0)] == pytest.approx(100.0)
        # 3rd row tips the median to 120: now 900 > 2.5 x 120 = a gross
        # overpay anomaly — clipped FIRST, leaving the honest mean 110
        await repo.add_sale("b", 4, 0, 120.0)
        assert (await repo.get_price_cache("b"))[(4, 0)] == pytest.approx(110.0)

    async def test_two_close_rows_use_plain_median(self, session):
        # no anomaly between them -> 2-row group falls back to the median
        repo = HistoryRepository(session)
        await repo.add_sale("n", 4, 0, 100.0)
        await repo.add_sale("n", 4, 0, 140.0)
        assert (await repo.get_price_cache("n"))[(4, 0)] == pytest.approx(120.0)

    async def test_single_row_price(self, session):
        repo = HistoryRepository(session)
        await repo.add_sale("c", 4, 0, 777.0)
        assert (await repo.get_price_cache("c"))[(4, 0)] == pytest.approx(777.0)


class TestWindows:
    async def test_window_avg(self, session):
        repo = HistoryRepository(session)
        now = datetime.now(UTC)
        await repo.add_sale("a", 4, 0, 100.0, created_at=now - timedelta(hours=1))
        await repo.add_sale("a", 4, 0, 200.0, created_at=now - timedelta(hours=30))
        assert await repo.window_avg("a", 4, 0, hours=24) == pytest.approx(100.0)
        assert await repo.window_avg("a", 4, 0, hours=24, offset_hours=24) == pytest.approx(200.0)

    async def test_fast_adapt_weight(self, session):
        repo = HistoryRepository(session)
        await _fill(repo, prices=[100, 100, 100, 100, 100, 200])
        plain = (await repo.get_price_cache("a"))[(4, 0)]
        weighted = (await repo.get_price_cache("a", fast_adapt_weight=3.0))[(4, 0)]
        assert weighted is not None and plain is not None
        assert weighted > plain  # recent spike weighs more

    async def test_window_spread(self, session):
        repo = HistoryRepository(session)
        now = datetime.now(UTC)
        await repo.add_sale("a", 4, 0, 100.0, created_at=now - timedelta(hours=1))
        await repo.add_sale("a", 4, 0, 110.0, created_at=now - timedelta(hours=2))
        spread = await repo.window_spread_pct("a", 4, 0, hours=24)
        assert spread == pytest.approx(10 / 105 * 100, rel=0.01)

    async def test_daily_avg(self, session):
        repo = HistoryRepository(session)
        now = datetime.now(UTC)
        await repo.add_sale("a", 4, 0, 100.0, created_at=now - timedelta(days=1))
        await repo.add_sale("a", 4, 0, 300.0, created_at=now - timedelta(days=1))
        series = await repo.daily_avg("a", 4, 0, days=7)
        assert len(series) == 1
        assert series[0][1] == pytest.approx(200.0)
        assert series[0][2] == 2

    async def test_bulk_insert_and_cap(self, session):
        repo = HistoryRepository(session, rows_per_item=5)
        base = datetime.now(UTC)
        rows = [
            {
                "item_id": "a",
                "quality": 4,
                "upgrade": 0,
                "price": float(p + 1),
                "created_at": base + timedelta(seconds=p),
            }
            for p in range(10)
        ]
        inserted = await repo.bulk_insert(rows)
        assert inserted == 10
        assert await repo.sample_size("a", 4, 0) == 5

    async def test_price_cache(self, session):
        repo = HistoryRepository(session)
        await repo.add_sale("a", 4, 0, 100.0)
        await repo.add_sale("a", 4, 15, 500.0)
        cache = await repo.get_price_cache("a")
        assert cache[(4, 0)] == pytest.approx(100.0)
        assert cache[(4, 15)] == pytest.approx(500.0)


class TestPriceCacheMonotonicity:
    """get_price_cache caps lower sharpening levels by the cheapest known
    higher-level average of the same quality (live bug: an overpay outlier
    made Магма (+0) average 5.4M while +15 sold for less)."""

    async def test_plus14_capped_by_plus15(self, session):
        repo = HistoryRepository(session)
        # +14 sells inflated above +15 due to a single overpay-style cluster
        await _fill(repo, item="magma", q=4, u=14, prices=[300e6, 310e6, 295e6, 305e6])
        await _fill(repo, item="magma", q=4, u=15, prices=[250e6, 240e6, 260e6, 255e6])
        cache = await repo.get_price_cache("magma", monotonic_min_samples=0)
        assert cache[(4, 15)] == pytest.approx(251_250_000.0)
        # +14 robust avg (~302.5M) must be capped down to the +15 average
        assert cache[(4, 14)] == pytest.approx(cache[(4, 15)])

    async def test_monotonic_series_untouched(self, session):
        repo = HistoryRepository(session)
        await _fill(repo, item="rose", q=4, u=0, prices=[100.0, 102.0, 98.0, 101.0])
        await _fill(repo, item="rose", q=4, u=15, prices=[500.0, 510.0, 490.0, 505.0])
        cache = await repo.get_price_cache("rose")
        assert cache[(4, 0)] == pytest.approx(100.25)
        assert cache[(4, 15)] == pytest.approx(501.25)

    async def test_cap_propagates_downward_chain(self, session):
        repo = HistoryRepository(session)
        await _fill(repo, item="chain", q=4, u=13, prices=[400.0, 410.0, 390.0, 405.0])
        await _fill(repo, item="chain", q=4, u=14, prices=[350.0, 360.0, 340.0, 355.0])
        await _fill(repo, item="chain", q=4, u=15, prices=[300.0, 310.0, 290.0, 305.0])
        cache = await repo.get_price_cache("chain", monotonic_min_samples=0)
        # +13 capped by min(+14, +15); +14 capped by +15; +15 untouched
        assert cache[(4, 15)] == pytest.approx(301.25)
        assert cache[(4, 14)] == pytest.approx(301.25)
        assert cache[(4, 13)] == pytest.approx(301.25)


class TestHistoryNaturalDedupT4:
    async def test_bulk_insert_deduplicates_identical_rows_in_same_batch(self, session) -> None:
        from datetime import UTC, datetime

        from database.repositories.history import HistoryRepository

        repo = HistoryRepository(session)
        ts = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)
        rows = [
            {"item_id": "y5vw", "quality": 4, "upgrade": 0, "price": 500_000.0, "created_at": ts},
            {"item_id": "y5vw", "quality": 4, "upgrade": 0, "price": 500_000.0, "created_at": ts},
        ]
        await repo.bulk_insert(rows)
        assert await repo.sample_size("y5vw", 4, 0) == 1

    async def test_add_sale_twice_with_identical_key_stores_once(self, session) -> None:
        from datetime import UTC, datetime

        from database.repositories.history import HistoryRepository

        repo = HistoryRepository(session)
        ts = datetime(2026, 12, 1, 13, 0, 0, tzinfo=UTC)
        await repo.add_sale("y5vw", 4, 0, 600_000.0, created_at=ts)
        await repo.add_sale("y5vw", 4, 0, 600_000.0, created_at=ts)
        assert await repo.sample_size("y5vw", 4, 0) == 1


async def test_auction_history_check_constraints_reject_invalid_values(session_factory) -> None:
    import pytest
    from sqlalchemy.exc import IntegrityError

    from database.orm import AuctionHistoryRow

    async with session_factory() as ses:
        ses.add(AuctionHistoryRow(item_id="y5vw", quality=0, upgrade=0, price=-10.0, amount=1))
        with pytest.raises(IntegrityError):
            await ses.commit()


async def test_bulk_insert_drops_missing_created_at_and_chunked_anomaly_eviction(session) -> None:
    from metrics.metrics import MetricsCollector

    m = MetricsCollector(enabled=False)
    repo = HistoryRepository(session, rows_per_item=10, metrics=m)
    ts = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)

    # Row without created_at is dropped and increments history_rows_invalid_dropped
    fresh = await repo.filter_new(
        [
            {"item_id": "y5vw", "quality": 4, "upgrade": 0, "price": 500.0},
            {"item_id": "y5vw", "quality": 4, "upgrade": 0, "price": 500.0, "created_at": ts},
        ]
    )
    assert len(fresh) == 1
    assert m.get("history_rows_invalid_dropped") == 1.0

    ins = await repo.bulk_insert(
        [
            {"item_id": "y5vw", "quality": 4, "upgrade": 0, "price": 600.0},
            {"item_id": "y5vw", "quality": 4, "upgrade": 0, "price": 600.0, "created_at": ts},
        ]
    )
    assert ins == 1
    assert m.get("history_rows_invalid_dropped") == 2.0

    # add_sale explicitly defaults created_at to now(UTC)
    assert await repo.add_sale("y5vw", 4, 0, 700.0) == 1
    assert await repo.sample_size("y5vw", 4, 0) == 2

    # Chunked eviction of >500 anomalies without hitting SQLite bind limits
    repo_big = HistoryRepository(session, rows_per_item=600)
    normal_rows = [
        {
            "item_id": "chunk_item",
            "quality": 4,
            "upgrade": 0,
            "price": 100.0 + (i % 5),
            "created_at": ts + timedelta(seconds=i),
        }
        for i in range(600)
    ]
    anom_rows = [
        {
            "item_id": "chunk_item",
            "quality": 4,
            "upgrade": 0,
            "price": 50_000.0 + i,
            "created_at": ts + timedelta(minutes=20, seconds=i),
        }
        for i in range(520)
    ]
    await repo_big.bulk_insert(normal_rows + anom_rows)
    assert await repo_big.sample_size("chunk_item", 4, 0) == 600


async def test_sample_sizes_respects_window_days(session) -> None:
    repo = HistoryRepository(session)
    now = datetime.now(UTC)
    for i in range(5):
        await repo.add_sale("win_art", 4, 0, 1000.0, created_at=now - timedelta(days=20, minutes=i))
    for i in range(3):
        await repo.add_sale("win_art", 4, 0, 1200.0, created_at=now - timedelta(days=1, minutes=i))
    assert await repo.sample_size("win_art", 4, 0) == 8
    assert (await repo.sample_sizes("win_art", window_days=7))[(4, 0)] == 3
