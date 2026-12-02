"""Auction history repository: ring buffer (FIFO cap), sliding averages, rollups."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from database.orm import AuctionHistoryRow, DailyRollupRow


class HistoryRepository:
    def __init__(
        self,
        session: AsyncSession,
        rows_per_item: int = 50,
        cheapest_only: bool = False,
    ) -> None:
        self.session = session
        self.rows_per_item = rows_per_item
        self.cheapest_only = cheapest_only

    async def add_sale(
        self,
        item_id: str,
        quality: int,
        upgrade: int,
        price: float,
        amount: int = 1,
        source: str = "history",
        created_at: datetime | None = None,
    ) -> AuctionHistoryRow:
        row = AuctionHistoryRow(
            item_id=item_id,
            quality=quality,
            upgrade=upgrade,
            price=price,
            amount=max(1, amount),
            source=source,
        )
        if created_at is not None:
            row.created_at = created_at
        self.session.add(row)
        await self.session.flush()
        await self._enforce_cap(item_id, quality, upgrade)
        return row

    async def _enforce_cap(self, item_id: str, quality: int, upgrade: int) -> None:
        """Ring buffer: keep at most N rows per (item, quality, upgrade).

        FIFO eviction by default; in cheapest_only mode evict the priciest rows.
        """
        count = await self.session.scalar(
            select(func.count(AuctionHistoryRow.id)).where(
                AuctionHistoryRow.item_id == item_id,
                AuctionHistoryRow.quality == quality,
                AuctionHistoryRow.upgrade == upgrade,
            )
        )
        excess = (count or 0) - self.rows_per_item
        if excess <= 0:
            return
        order = (
            AuctionHistoryRow.price.desc()
            if self.cheapest_only
            else AuctionHistoryRow.created_at.asc()
        )
        stale_ids = (
            await self.session.scalars(
                select(AuctionHistoryRow.id)
                .where(
                    AuctionHistoryRow.item_id == item_id,
                    AuctionHistoryRow.quality == quality,
                    AuctionHistoryRow.upgrade == upgrade,
                )
                .order_by(order, AuctionHistoryRow.id.asc())
                .limit(excess)
            )
        ).all()
        if stale_ids:
            await self.session.execute(
                delete(AuctionHistoryRow).where(AuctionHistoryRow.id.in_(stale_ids))
            )

    async def bulk_insert(self, rows: Sequence[dict[str, Any]]) -> int:
        inserted = 0
        for r in rows:
            await self.add_sale(
                item_id=str(r["item_id"]),
                quality=int(r.get("quality", 0)),
                upgrade=int(r.get("upgrade", 0)),
                price=float(r["price"]),
                amount=int(r.get("amount", 1)),
                source=str(r.get("source", "history")),
                created_at=r.get("created_at"),
            )
            inserted += 1
        return inserted

    async def get_avg(
        self,
        item_id: str,
        quality: int,
        upgrade: int,
        window_days: int | None = None,
        fast_adapt_weight: float = 1.0,
    ) -> float | None:
        """Sliding average; recent third of the window weighs `fast_adapt_weight` x."""
        stmt = select(AuctionHistoryRow.price, AuctionHistoryRow.amount).where(
            AuctionHistoryRow.item_id == item_id,
            AuctionHistoryRow.quality == quality,
            AuctionHistoryRow.upgrade == upgrade,
        )
        if window_days:
            since = datetime.now(UTC) - timedelta(days=window_days)
            stmt = stmt.where(AuctionHistoryRow.created_at >= since)
        rows = (await self.session.execute(stmt)).all()
        if not rows:
            return None
        prices = [float(p) for p, _ in rows]
        amounts = [max(1, int(a)) for _, a in rows]
        total = sum(amounts)
        base_avg = sum(p * a for p, a in zip(prices, amounts, strict=True)) / total
        if fast_adapt_weight <= 1.0 or len(rows) < 3:
            return base_avg
        recent_n = max(1, len(rows) // 3)
        recent = rows[-recent_n:]
        recent_avg = sum(float(p) for p, _ in recent) / len(recent)
        weight = fast_adapt_weight
        return (base_avg + recent_avg * (weight - 1.0)) / weight

    async def sample_size(self, item_id: str, quality: int, upgrade: int) -> int:
        return int(
            await self.session.scalar(
                select(func.count(AuctionHistoryRow.id)).where(
                    AuctionHistoryRow.item_id == item_id,
                    AuctionHistoryRow.quality == quality,
                    AuctionHistoryRow.upgrade == upgrade,
                )
            )
            or 0
        )

    async def get_price_cache(
        self, item_id: str, window_days: int | None = None, fast_adapt_weight: float = 1.0
    ) -> dict[tuple[int, int], float]:
        """Avg prices for all (quality, upgrade) pairs of the item."""
        stmt = select(
            AuctionHistoryRow.quality,
            AuctionHistoryRow.upgrade,
            func.sum(AuctionHistoryRow.price * AuctionHistoryRow.amount),
            func.sum(AuctionHistoryRow.amount),
        ).where(AuctionHistoryRow.item_id == item_id)
        if window_days:
            since = datetime.now(UTC) - timedelta(days=window_days)
            stmt = stmt.where(AuctionHistoryRow.created_at >= since)
        stmt = stmt.group_by(AuctionHistoryRow.quality, AuctionHistoryRow.upgrade)
        rows = (await self.session.execute(stmt)).all()
        cache: dict[tuple[int, int], float] = {}
        for quality, upgrade, total, amount in rows:
            if amount:
                cache[(int(quality), int(upgrade))] = float(total) / float(amount)
        return cache

    async def window_avg(
        self,
        item_id: str,
        quality: int,
        upgrade: int,
        hours: int,
        offset_hours: int = 0,
    ) -> float | None:
        """Avg over [now-offset-hours, now-offset] window."""
        now = datetime.now(UTC)
        end = now - timedelta(hours=offset_hours)
        start = end - timedelta(hours=hours)
        value = await self.session.scalar(
            select(func.avg(AuctionHistoryRow.price)).where(
                AuctionHistoryRow.item_id == item_id,
                AuctionHistoryRow.quality == quality,
                AuctionHistoryRow.upgrade == upgrade,
                AuctionHistoryRow.created_at >= start,
                AuctionHistoryRow.created_at < end,
            )
        )
        return float(value) if value is not None else None

    async def window_count(
        self, item_id: str, quality: int, upgrade: int, hours: int, offset_hours: int = 0
    ) -> int:
        now = datetime.now(UTC)
        end = now - timedelta(hours=offset_hours)
        start = end - timedelta(hours=hours)
        return int(
            await self.session.scalar(
                select(func.count(AuctionHistoryRow.id)).where(
                    AuctionHistoryRow.item_id == item_id,
                    AuctionHistoryRow.quality == quality,
                    AuctionHistoryRow.upgrade == upgrade,
                    AuctionHistoryRow.created_at >= start,
                    AuctionHistoryRow.created_at < end,
                )
            )
            or 0
        )

    async def window_spread_pct(
        self, item_id: str, quality: int, upgrade: int, hours: int
    ) -> float | None:
        """(max-min)/avg * 100 over the last `hours` — stabilization check."""
        now = datetime.now(UTC)
        start = now - timedelta(hours=hours)
        row = (
            await self.session.execute(
                select(
                    func.min(AuctionHistoryRow.price),
                    func.max(AuctionHistoryRow.price),
                    func.avg(AuctionHistoryRow.price),
                ).where(
                    AuctionHistoryRow.item_id == item_id,
                    AuctionHistoryRow.quality == quality,
                    AuctionHistoryRow.upgrade == upgrade,
                    AuctionHistoryRow.created_at >= start,
                )
            )
        ).one()
        lo, hi, avg = row
        if lo is None or hi is None or not avg:
            return None
        return (float(hi) - float(lo)) / float(avg) * 100.0

    async def daily_avg(
        self, item_id: str, quality: int, upgrade: int, days: int = 30
    ) -> list[tuple[str, float, int]]:
        """(day, avg_price, volume) series, oldest first."""
        since = datetime.now(UTC) - timedelta(days=days)
        day_col = func.date(AuctionHistoryRow.created_at)
        stmt = (
            select(
                day_col.label("day"),
                func.sum(AuctionHistoryRow.price * AuctionHistoryRow.amount)
                / func.sum(AuctionHistoryRow.amount),
                func.sum(AuctionHistoryRow.amount),
            )
            .where(
                AuctionHistoryRow.item_id == item_id,
                AuctionHistoryRow.quality == quality,
                AuctionHistoryRow.upgrade == upgrade,
                AuctionHistoryRow.created_at >= since,
            )
            .group_by(day_col)
            .order_by(day_col)
        )
        rows = (await self.session.execute(stmt)).all()
        return [(str(d), float(avg), int(vol or 0)) for d, avg, vol in rows]

    async def sale_points(
        self, item_id: str, quality: int, upgrade: int, days: int = 30
    ) -> list[tuple[datetime, float, int]]:
        """Raw ``(sold_at, price, amount)`` sale points, oldest first.

        Keeps intra-day granularity so charted sales on the same day do not
        collapse into a single vertical line.
        """
        since = datetime.now(UTC) - timedelta(days=days)
        stmt = (
            select(AuctionHistoryRow.created_at, AuctionHistoryRow.price,
                   AuctionHistoryRow.amount)
            .where(
                AuctionHistoryRow.item_id == item_id,
                AuctionHistoryRow.quality == quality,
                AuctionHistoryRow.upgrade == upgrade,
                AuctionHistoryRow.created_at >= since,
            )
            .order_by(AuctionHistoryRow.created_at.asc(), AuctionHistoryRow.id.asc())
        )
        rows = (await self.session.execute(stmt)).all()
        out: list[tuple[datetime, float, int]] = []
        for created_at, price, amount in rows:
            if created_at is None:
                continue
            if created_at.tzinfo is None:
                created_at = created_at.replace(tzinfo=UTC)
            out.append((created_at, float(price), max(1, int(amount or 1))))
        return out

    async def rollup_daily(self, day: str | None = None) -> int:
        """Aggregate raw rows into daily_rollup for the given UTC day (default: yesterday)."""
        if day is None:
            day = (datetime.now(UTC) - timedelta(days=1)).strftime("%Y-%m-%d")
        day_col = func.date(AuctionHistoryRow.created_at)
        stmt = (
            select(
                AuctionHistoryRow.item_id,
                AuctionHistoryRow.quality,
                AuctionHistoryRow.upgrade,
                func.avg(AuctionHistoryRow.price),
                func.min(AuctionHistoryRow.price),
                func.max(AuctionHistoryRow.price),
                func.sum(AuctionHistoryRow.amount),
            )
            .where(day_col == day)
            .group_by(
                AuctionHistoryRow.item_id, AuctionHistoryRow.quality, AuctionHistoryRow.upgrade
            )
        )
        rows = (await self.session.execute(stmt)).all()
        for item_id, quality, upgrade, avg_p, min_p, max_p, vol in rows:
            existing = await self.session.scalar(
                select(DailyRollupRow).where(
                    DailyRollupRow.day == day,
                    DailyRollupRow.item_id == item_id,
                    DailyRollupRow.quality == quality,
                    DailyRollupRow.upgrade == upgrade,
                )
            )
            if existing is None:
                self.session.add(
                    DailyRollupRow(
                        day=day,
                        item_id=item_id,
                        quality=int(quality),
                        upgrade=int(upgrade),
                        avg_price=float(avg_p),
                        min_price=float(min_p),
                        max_price=float(max_p),
                        volume=int(vol or 0),
                    )
                )
            else:
                existing.avg_price = float(avg_p)
                existing.min_price = float(min_p)
                existing.max_price = float(max_p)
                existing.volume = int(vol or 0)
        await self.session.flush()
        return len(rows)

    async def get_rollup_series(
        self, item_id: str, quality: int, upgrade: int, days: int = 90
    ) -> list[DailyRollupRow]:
        stmt = (
            select(DailyRollupRow)
            .where(
                DailyRollupRow.item_id == item_id,
                DailyRollupRow.quality == quality,
                DailyRollupRow.upgrade == upgrade,
            )
            .order_by(DailyRollupRow.day.desc())
            .limit(days)
        )
        rows = (await self.session.scalars(stmt)).all()
        return list(reversed(rows))

    async def prune_older_than(self, days: int) -> int:
        cutoff = datetime.now(UTC) - timedelta(days=days)
        result = await self.session.execute(
            delete(AuctionHistoryRow).where(AuctionHistoryRow.created_at < cutoff)
        )
        return int(getattr(result, "rowcount", 0) or 0)

    async def get_stats(self) -> dict[str, int]:
        total = int(await self.session.scalar(select(func.count(AuctionHistoryRow.id))) or 0)
        items = int(
            await self.session.scalar(select(func.count(func.distinct(AuctionHistoryRow.item_id))))
            or 0
        )
        return {"rows": total, "items": items}
