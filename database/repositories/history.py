"""Auction history repository: ring buffer (FIFO cap), sliding averages, rollups."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.ext.asyncio import AsyncSession

from database.orm import AuctionHistoryRow, DailyRollupRow


def _percentile(sorted_vals: list[float], q: float) -> float:
    """Linear-interpolated percentile of an already-sorted list (0..1)."""
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    pos = (len(sorted_vals) - 1) * max(0.0, min(1.0, q))
    lo = int(pos)
    hi = min(lo + 1, len(sorted_vals) - 1)
    frac = pos - lo
    return sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac


def _median(vals: list[float]) -> float:
    return _percentile(sorted(vals), 0.5)


def _wavg(pairs: Sequence[tuple[float, int]]) -> float:
    total = sum(a for _, a in pairs) or 1
    return sum(p * a for p, a in pairs) / total


#: Outlier bounds relative to the group median: a sale above ``2.5 x`` or
#: below ``0.25 x`` the median is considered nonsense (live bug: 5 000 000 at
#: a 100 000 median) and gets evicted from the ring buffer BEFORE the oldest
#: rows, and clipped out of every robust average.
OUTLIER_HIGH_MULT: float = 2.5
OUTLIER_LOW_MULT: float = 0.25


def _is_outlier(price: float, median: float) -> bool:
    """True when ``price`` deviates absurdly from the group median."""
    if median <= 0:
        return False
    return price > OUTLIER_HIGH_MULT * median or price < OUTLIER_LOW_MULT * median


def _robust_avg(prices: list[float], amounts: list[int] | None = None) -> float | None:
    """Outlier-resistant average price for one ``(item, quality, upgrade)`` group.

    Live bug: a single overpay sale (e.g. ``50 000 000`` among sales around
    ``100 000``) dragged the DB average to millions and produced absurd
    ``+5000 %`` profit notifications. Rules:

    * first pass — clip hard anomalies against the median: anything above
      ``2.5 x median`` or below ``0.25 x median`` (5 000 000 at a 100 000
      median) never contributes to the average;
    * ``>= 4`` records — additionally apply the Tukey fence: drop points
      outside ``[Q1 - 1.5*IQR, Q3 + 1.5*IQR]`` AND anything above ``3 x
      median``; weighted-average the survivors (fall back to the median when
      the filter would remove everything);
    * ``2-3`` records — plain median (too few points to trust IQR);
    * ``1`` record — its own price.
    """
    n = len(prices)
    if n == 0:
        return None
    if amounts is None or len(amounts) != n:
        amounts = [1] * n
    pairs = [(float(p), max(1, int(a))) for p, a in zip(prices, amounts, strict=True)]
    if n == 1:
        return pairs[0][0]
    vals = sorted(p for p, _ in pairs)
    # Anomaly-first clipping: gross median-deviants are cut before any of the
    # other rules get a chance to weigh them in. The bounds use the LOWER
    # median (element at index (n-1)//2): with an even count the interpolated
    # midpoint would let a single gross overpay hide behind itself — e.g.
    # [100, 900] has interp median 500 (900 <= 2.5*500), but against the
    # lower median 100 the 900 sale is a clear >2.5x anomaly and must be
    # clipped immediately, leaving the honest price 100.
    med_lo = vals[(len(vals) - 1) // 2]
    pairs = [pa for pa in pairs if not _is_outlier(pa[0], med_lo)] or pairs
    if not pairs:
        return med_lo
    vals = sorted(p for p, _ in pairs)
    med = _percentile(vals, 0.5)
    if n <= 3:
        return _median([p for p, _ in pairs])
    vals = sorted(p for p, _ in pairs)
    med = _percentile(vals, 0.5)
    q1 = _percentile(vals, 0.25)
    q3 = _percentile(vals, 0.75)
    iqr = q3 - q1
    lo = q1 - 1.5 * iqr
    hi = q3 + 1.5 * iqr
    cap = 3.0 * med if med > 0 else float("inf")
    kept = [(p, a) for p, a in pairs if lo <= p <= hi and p <= cap]
    if not kept:
        return med
    return _wavg(kept)


def _to_utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _dialect_insert(session: AsyncSession):
    bind = session.get_bind()
    name = bind.dialect.name if bind is not None else "sqlite"
    return (postgresql if name == "postgresql" else sqlite).insert


class HistoryRepository:
    def __init__(
        self,
        session: AsyncSession,
        rows_per_item: int = 500,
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
        dt = _to_utc(created_at) if created_at is not None else datetime.now(UTC)
        ins_fn = _dialect_insert(self.session)
        stmt = (
            ins_fn(AuctionHistoryRow)
            .values(
                item_id=item_id,
                quality=quality,
                upgrade=upgrade,
                price=price,
                amount=max(1, amount),
                source=source,
                created_at=dt,
            )
            .on_conflict_do_nothing(
                index_elements=["item_id", "quality", "upgrade", "created_at", "price"]
            )
        )
        await self.session.execute(stmt)
        await self._enforce_cap(item_id, quality, upgrade)
        res = await self.session.execute(
            select(AuctionHistoryRow)
            .where(
                AuctionHistoryRow.item_id == item_id,
                AuctionHistoryRow.quality == quality,
                AuctionHistoryRow.upgrade == upgrade,
                AuctionHistoryRow.created_at == dt,
                AuctionHistoryRow.price == price,
            )
            .limit(1)
        )
        existing = res.scalar_one_or_none()
        if existing is not None:
            return existing
        return AuctionHistoryRow(
            item_id=item_id,
            quality=quality,
            upgrade=upgrade,
            price=price,
            amount=max(1, amount),
            source=source,
            created_at=dt,
        )

    async def _enforce_cap(self, item_id: str, quality: int, upgrade: int) -> None:
        """Ring buffer: keep at most N (50) rows per (item, quality, upgrade).

        Eviction priority (live bug: a single 5 000 000 overpay survived while
        honest old sales rotated out): **anomalous prices first** — any row
        above ``2.5 x`` or below ``0.25 x`` the group median is nonsense and
        gets deleted before anything else; only when no anomalies remain are
        the oldest rows evicted (FIFO by sale time). ``cheapest_only`` mode
        still prefers the priciest rows after the anomaly pass.
        """
        rows = (
            await self.session.execute(
                select(
                    AuctionHistoryRow.id,
                    AuctionHistoryRow.price,
                    AuctionHistoryRow.created_at,
                ).where(
                    AuctionHistoryRow.item_id == item_id,
                    AuctionHistoryRow.quality == quality,
                    AuctionHistoryRow.upgrade == upgrade,
                )
            )
        ).all()
        excess = len(rows) - self.rows_per_item
        if excess <= 0:
            return
        med = _median([float(p) for _, p, _ in rows])
        anomalous = [int(rid) for rid, p, _ in rows if _is_outlier(float(p), med)]
        doomed: list[int] = []
        if anomalous:
            # price-descending inside the anomaly set: the wildest junk dies first
            price_by_id = {int(rid): float(p) for rid, p, _ in rows}
            anomalous.sort(key=lambda rid: -price_by_id.get(rid, 0.0))
            doomed.extend(anomalous[:excess])
        remaining = excess - len(doomed)
        if remaining > 0:
            doomed_set = set(doomed)
            rest = [r for r in rows if int(r[0]) not in doomed_set]
            if self.cheapest_only:
                rest.sort(key=lambda r: (-float(r[1]), r[0]))
            else:
                rest.sort(
                    key=lambda r: (
                        r[2] or datetime.min.replace(tzinfo=UTC),
                        int(r[0]),
                    )
                )
            doomed.extend(int(rid) for rid, *_ in rest[:remaining])
        if doomed:
            await self.session.execute(
                delete(AuctionHistoryRow).where(AuctionHistoryRow.id.in_(doomed))
            )

    async def bulk_insert(self, rows: Sequence[dict[str, Any]]) -> int:
        if not rows:
            return 0
        values: list[dict[str, Any]] = []
        tiers: set[tuple[str, int, int]] = set()
        now_utc = datetime.now(UTC)
        for r in rows:
            raw_dt = r.get("created_at")
            dt = (
                now_utc
                if raw_dt is None
                else (
                    _to_utc(raw_dt)
                    if isinstance(raw_dt, datetime)
                    else _to_utc(datetime.fromisoformat(str(raw_dt)))
                )
            )
            item_id = str(r["item_id"])
            quality = int(r.get("quality", 0))
            upgrade = int(r.get("upgrade", 0))
            price = float(r["price"])
            tiers.add((item_id, quality, upgrade))
            values.append(
                {
                    "item_id": item_id,
                    "quality": quality,
                    "upgrade": upgrade,
                    "price": price,
                    "amount": max(1, int(r.get("amount", 1))),
                    "source": str(r.get("source", "history")),
                    "created_at": dt,
                }
            )
        if not values:
            return 0
        ins_fn = _dialect_insert(self.session)
        inserted = 0
        for i in range(0, len(values), 500):
            chunk = values[i : i + 500]
            stmt = (
                ins_fn(AuctionHistoryRow)
                .values(chunk)
                .on_conflict_do_nothing(
                    index_elements=["item_id", "quality", "upgrade", "created_at", "price"]
                )
            )
            res = await self.session.execute(stmt)
            if res.rowcount and res.rowcount > 0:
                inserted += int(res.rowcount)
        for item_id, quality, upgrade in tiers:
            await self._enforce_cap(item_id, quality, upgrade)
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
        # Outlier-resistant average: single overpay sales must never drag the
        # tier baseline to millions (live bug: Магма +0 avg 5.4M -> +5000 %).
        base_avg = _robust_avg(prices, amounts)
        if base_avg is None:
            return None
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

    async def sample_sizes(self, item_id: str) -> dict[tuple[int, int], int]:
        stmt = (
            select(
                AuctionHistoryRow.quality,
                AuctionHistoryRow.upgrade,
                func.count(AuctionHistoryRow.id),
            )
            .where(AuctionHistoryRow.item_id == item_id)
            .group_by(AuctionHistoryRow.quality, AuctionHistoryRow.upgrade)
        )
        rows = await self.session.execute(stmt)
        return {(int(q), int(u)): int(cnt) for q, u, cnt in rows}

    async def get_price_cache(
        self, item_id: str, window_days: int | None = None, fast_adapt_weight: float = 1.0
    ) -> dict[tuple[int, int], float]:
        """Avg prices for all (quality, upgrade) pairs of the item.

        Rows are grouped in Python and averaged via :func:`_robust_avg`
        instead of a bare SQL ``SUM(price*amount)/SUM(amount)``, so one
        overpay sale can no longer poison the tier baseline.
        """
        stmt = select(
            AuctionHistoryRow.quality,
            AuctionHistoryRow.upgrade,
            AuctionHistoryRow.price,
            AuctionHistoryRow.amount,
            AuctionHistoryRow.id,
        ).where(AuctionHistoryRow.item_id == item_id)
        if window_days:
            since = datetime.now(UTC) - timedelta(days=window_days)
            stmt = stmt.where(AuctionHistoryRow.created_at >= since)
        stmt = stmt.order_by(AuctionHistoryRow.created_at.asc(), AuctionHistoryRow.id.asc())
        rows = (await self.session.execute(stmt)).all()
        groups: dict[tuple[int, int], list[tuple[float, int]]] = {}
        for quality, upgrade, price, amount, *_ in rows:
            key = (int(quality), int(upgrade))
            groups.setdefault(key, []).append((float(price), max(1, int(amount or 1))))
        cache: dict[tuple[int, int], float] = {}
        for key, pairs in groups.items():
            avg = _robust_avg([p for p, _ in pairs], [a for _, a in pairs])
            if avg is None:
                continue
            if fast_adapt_weight > 1.0 and len(pairs) >= 3:
                recent_n = max(1, len(pairs) // 3)
                recent_avg = sum(p for p, _ in pairs[-recent_n:]) / recent_n
                w = fast_adapt_weight
                avg = (avg + recent_avg * (w - 1.0)) / w
            cache[key] = avg

        # Monotonicity guard per quality: the average sale price of a lower
        # upgrade level can never exceed the minimum known average among the
        # higher sharpening levels of the same quality (live bug: an overpay
        # outlier made Магма (+0) average 5.4M while +15 sold for less).
        by_quality: dict[int, dict[int, float]] = {}
        for (quality, upgrade), avg in cache.items():
            by_quality.setdefault(quality, {})[upgrade] = avg
        for quality, levels in by_quality.items():
            running: float | None = None
            for upgrade in sorted(levels, reverse=True):
                avg = levels[upgrade]
                if running is not None and avg > running:
                    avg = running
                    cache[(quality, upgrade)] = avg
                running = avg if running is None else min(running, avg)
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
        pts = await self.sale_points(item_id, quality, upgrade, days=days)
        buckets: dict[str, list[tuple[float, int]]] = {}
        for dt, price, amount in pts:
            buckets.setdefault(dt.strftime("%Y-%m-%d"), []).append((price, amount))
        out: list[tuple[str, float, int]] = []
        for day_str in sorted(buckets):
            pairs = buckets[day_str]
            vol = sum(a for _, a in pairs)
            avg = sum(p * a for p, a in pairs) / (vol or 1)
            out.append((day_str, float(avg), int(vol)))
        return out

    async def sale_points(
        self, item_id: str, quality: int, upgrade: int, days: int = 30
    ) -> list[tuple[datetime, float, int]]:
        """Raw ``(sold_at, price, amount)`` sale points, oldest first.

        Keeps intra-day granularity so charted sales on the same day do not
        collapse into a single vertical line.
        """
        since = datetime.now(UTC) - timedelta(days=days)
        stmt = (
            select(AuctionHistoryRow.created_at, AuctionHistoryRow.price, AuctionHistoryRow.amount)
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
        start_dt = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=UTC)
        end_dt = start_dt + timedelta(days=1)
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
            .where(
                AuctionHistoryRow.created_at >= start_dt,
                AuctionHistoryRow.created_at < end_dt,
            )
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
