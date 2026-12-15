"""Auction history repository: ring buffer (FIFO cap), sliding averages, windows."""

from __future__ import annotations

import asyncio
import contextlib
import math
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import structlog
from sqlalchemy import delete, func, select
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.ext.asyncio import AsyncSession

from database.orm import AuctionHistoryRow

log = structlog.get_logger(__name__)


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


OUTLIER_HIGH_MULT: float = 2.5
OUTLIER_LOW_MULT: float = 0.25


def _is_outlier(price: float, median: float) -> bool:
    """True when ``price`` deviates absurdly from the group median."""
    if median <= 0:
        return False
    return price > OUTLIER_HIGH_MULT * median or price < OUTLIER_LOW_MULT * median


def _clip_gross_outliers(pairs: list[tuple[float, int]]) -> list[tuple[float, int]]:
    """Shared first-pass lower-median outlier filter (0.25x..2.5x)."""
    if len(pairs) <= 1:
        return list(pairs)
    vals = sorted(p for p, _ in pairs)
    med_lo = vals[(len(vals) - 1) // 2]
    return [pa for pa in pairs if not _is_outlier(pa[0], med_lo)] or list(pairs)


def _robust_avg(prices: list[float], amounts: list[int] | None = None) -> float | None:
    """Outlier-resistant average price for one ``(item, quality, upgrade)`` group.

    Uses the original sample size ``n = len(prices)`` to pick the branch:
    * ``n == 0`` -> ``None``;
    * ``n == 1`` -> its own price;
    * ``n <= 3`` -> median after lower-median gross anomaly clipping (``0.25x..2.5x``);
    * ``n >= 4`` -> weighted average after lower-median clipping + Tukey IQR fence
      and ``<= 3x median`` cap (falls back to median when all points are clipped).
    """
    n = len(prices)
    if n == 0:
        return None
    if amounts is None or len(amounts) != n:
        amounts = [1] * n
    pairs = [(float(p), max(1, int(a))) for p, a in zip(prices, amounts, strict=True)]
    if n == 1:
        return pairs[0][0]
    pairs = _clip_gross_outliers(pairs)
    vals = sorted(p for p, _ in pairs)
    med = _percentile(vals, 0.5)
    if n <= 3:
        return med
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


def _blend_recent(pairs: list[tuple[float, int]], fast_adapt_weight: float) -> float | None:
    """Compute robust average blended with the recent third when ``fast_adapt_weight > 1``."""
    base_avg = _robust_avg([p for p, _ in pairs], [a for _, a in pairs])
    if base_avg is None:
        return None
    if fast_adapt_weight <= 1.0 or len(pairs) < 3:
        return base_avg
    recent_n = max(1, len(pairs) // 3)
    recent_avg = sum(p for p, _ in pairs[-recent_n:]) / recent_n
    return (base_avg + recent_avg * (fast_adapt_weight - 1.0)) / fast_adapt_weight


def _to_utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _parse_created_at(raw_dt: Any, fallback_now: datetime | None = None) -> datetime | None:
    if raw_dt is None:
        return None
    if isinstance(raw_dt, datetime):
        return _to_utc(raw_dt)
    if isinstance(raw_dt, str):
        text = raw_dt.strip()
        if not text:
            return None
        try:
            return _to_utc(datetime.fromisoformat(text.replace("Z", "+00:00")))
        except ValueError:
            return None
    return None


def validate_history_row(
    item_id: str,
    quality: int,
    upgrade: int,
    price: float,
    amount: int,
    created_at: datetime | None,
) -> bool:
    """Validate numeric/date bounds before DB insert (DB-03c; no price rounding)."""
    if not item_id or len(item_id) > 32:
        return False
    if not (0 <= quality <= 5) or not (0 <= upgrade <= 15):
        return False
    if not math.isfinite(price) or price <= 0 or price > 10_000_000_000:
        return False
    return not (amount < 1 or created_at is None)


def _dialect_insert(session: AsyncSession) -> Any:
    bind = session.get_bind()
    name = bind.dialect.name if bind is not None else "sqlite"
    return (postgresql if name == "postgresql" else sqlite).insert


class HistoryRepository:
    def __init__(
        self,
        session: AsyncSession,
        rows_per_item: int = 500,
        cheapest_only: bool = False,
        metrics: Any = None,
    ) -> None:
        self.session = session
        self.rows_per_item = rows_per_item
        self.cheapest_only = cheapest_only
        self.metrics = metrics

    def _inc_invalid(self) -> None:
        if self.metrics is not None:
            with contextlib.suppress(Exception):
                self.metrics.inc("history_rows_invalid_dropped")

    async def add_sale(
        self,
        item_id: str,
        quality: int,
        upgrade: int,
        price: float,
        amount: int = 1,
        source: str = "history",
        created_at: datetime | None = None,
    ) -> int:
        """Thin validated wrapper over bulk_insert([row]); returns inserted count (0 or 1)."""
        return await self.bulk_insert(
            [
                {
                    "item_id": item_id,
                    "quality": quality,
                    "upgrade": upgrade,
                    "price": price,
                    "amount": amount,
                    "source": source,
                    "created_at": created_at or datetime.now(UTC),
                }
            ]
        )

    def _evict_order(self, records: Sequence[tuple[datetime, float, int]]) -> list[int]:
        """Primary-key-free eviction order over ``(created_at, price, seq)`` records.

        Element 0 dies first; the final tie-break is the monotonic ``seq``, never dict
        or hash order, so SQLite and PostgreSQL agree on the same victim set (DB-22).
        ``seq >= 0`` identifies a candidate of the current batch, ``seq < 0`` an
        already-persisted row — which always wins a tie because it owns the lower
        primary key that :meth:`_enforce_cap` breaks ties with.
        """
        if self.cheapest_only:
            # "Keep the cheapest": most expensive first, oldest first on ties.
            return [seq for _, _, seq in sorted(records, key=lambda r: (-r[1], r[0], r[2]))]
        # FIFO: strictly oldest first.
        return [seq for _, _, seq in sorted(records, key=lambda r: (r[0], r[1], r[2]))]

    def _retained_seqs(self, records: Sequence[tuple[datetime, float, int]]) -> set[int]:
        """Subset of ``seq`` ids kept by the ring buffer after a full-tier rewrite.

        Mirrors :meth:`_enforce_cap` EXACTLY (same median basis — the post-write pool;
        same anomaly pass — gross anomalies die first, most expensive first, and under
        ``cheapest_only`` only HIGH-side ones because low outliers are exactly what that
        mode keeps, DB-23; same retention walk).  The NEWEST ``rows_per_item`` rows
        survive in FIFO mode, the CHEAPEST ones under ``cheapest_only``.  ``seq`` is a
        caller-assigned unique tie-break surrogate for the primary key (lower seq ==
        lower PK == written earlier == loses ties), so filter_new's pre-filter never
        rejects a row that :meth:`_enforce_cap` would have kept (DB-22).
        """
        cap = self.rows_per_item
        if cap <= 0:
            return set()
        if len(records) <= cap:
            return {seq for _, _, seq in records}
        med = _median([p for _, p, _ in records])
        anomalous = [(dt, p, seq) for dt, p, seq in records if _is_outlier(p, med)]
        if self.cheapest_only:
            anomalous = [rec for rec in anomalous if rec[1] > OUTLIER_HIGH_MULT * med]
        # Most expensive anomalies die first, lowest seq (= lowest PK) first on ties.
        doomed_anom = {seq for _, _, seq in sorted(anomalous, key=lambda r: (-r[1], r[2]))[:cap]}
        kept = [rec for rec in records if rec[2] not in doomed_anom]
        survivors = max(0, cap - len(doomed_anom))
        ordered = self._evict_order(kept)  # eviction order; element 0 dies first
        return set(ordered[len(ordered) - survivors :] if survivors else [])

    async def _admit(
        self,
        candidates: Sequence[dict[str, Any]],
        existing_dates: Sequence[datetime],
        existing_prices: Sequence[float],
    ) -> list[dict[str, Any]]:
        """Rows from ``candidates`` that actually survive the ring-buffer cap.

        Used by :meth:`filter_new` (pre-insert pre-filter) so both entry points agree
        with what :meth:`_enforce_cap` keeps afterwards: a row that cannot survive the
        cap is never offered for insertion (DB-22 — no insert-then-evict churn, no
        pointless cache invalidation). Retention is purely temporal in FIFO mode;
        under ``cheapest_only`` it keeps the cheapest rows and never prefers dropping
        cheap ones (DB-23). Gross anomalies ARE rejected up-front here with exactly
        the same median basis :meth:`_enforce_cap` will use after the write, so the
        anomaly pass stays consistent between the two paths.

        Existing rows win ties against candidates because they already own the lower
        primary keys used as the stable tie-break. Returns survivors in write-priority
        order: cheapest-first under ``cheapest_only``, newest-first otherwise.
        """
        cap = self.rows_per_item
        if cap <= 0:
            return []
        cand_list = list(candidates)
        n_live = min(len(existing_dates), len(existing_prices))
        live_dts = [_to_utc(dt) for dt in list(existing_dates)[:n_live]]
        live_prices = [float(x) for x in list(existing_prices)[:n_live]]
        cand_dts = [_to_utc(r["created_at"]) for r in cand_list]
        cand_prices = [float(r["price"]) for r in cand_list]
        # seq mirrors the future primary key: persisted rows always sort before any
        # candidate of the current batch, candidates keep their relative write order.
        pool: list[tuple[datetime, float, int]] = [
            (live_dts[i], live_prices[i], i - len(cand_list)) for i in range(n_live)
        ] + [(cand_dts[i], cand_prices[i], i) for i in range(len(cand_list))]
        retained = self._retained_seqs(pool)
        survivors = [r for i, r in enumerate(cand_list) if i in retained]
        if self.cheapest_only:
            survivors.sort(key=lambda r: (float(r["price"]), _to_utc(r["created_at"])))
        else:
            survivors.sort(key=lambda r: _to_utc(r["created_at"]), reverse=True)
        return survivors

    async def filter_new(
        self, rows: Sequence[dict[str, Any]], retention_days: int = 90
    ) -> list[dict[str, Any]]:
        """Drop duplicates and rows older than an already-full ring buffer tier (DB-07)."""
        if not rows:
            return []
        now_utc = datetime.now(UTC)
        cutoff = now_utc - timedelta(days=retention_days)
        by_item: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            raw_dt = r.get("created_at")
            dt = _parse_created_at(raw_dt, now_utc)
            if dt is None:
                self._inc_invalid()
                continue
            try:
                item_id = str(r["item_id"])
                quality = int(r.get("quality", 0))
                upgrade = int(r.get("upgrade", 0))
                price = float(r["price"])
                amount = int(r.get("amount", 1))
            except (KeyError, TypeError, ValueError):
                self._inc_invalid()
                continue
            if not validate_history_row(item_id, quality, upgrade, price, amount, dt):
                self._inc_invalid()
                continue
            by_item.setdefault(item_id, []).append(
                {
                    "item_id": item_id,
                    "quality": quality,
                    "upgrade": upgrade,
                    "price": price,
                    "amount": max(1, amount),
                    "source": str(r.get("source", "history")),
                    "created_at": dt,
                }
            )

        out: list[dict[str, Any]] = []
        for item_id, item_rows in by_item.items():
            existing_rows = (
                await self.session.execute(
                    select(
                        AuctionHistoryRow.quality,
                        AuctionHistoryRow.upgrade,
                        AuctionHistoryRow.price,
                        AuctionHistoryRow.created_at,
                    ).where(
                        AuctionHistoryRow.item_id == item_id,
                        AuctionHistoryRow.created_at >= cutoff,
                    )
                )
            ).all()
            existing_keys: set[tuple[int, int, float, datetime]] = set()
            tier_dts: dict[tuple[int, int], list[datetime]] = {}
            tier_prices: dict[tuple[int, int], list[float]] = {}
            for q, u, p, c_at in existing_rows:
                if c_at is None:
                    continue
                dt_utc = _to_utc(c_at)
                key = (int(q), int(u), float(p), dt_utc)
                existing_keys.add(key)
                tier_dts.setdefault((int(q), int(u)), []).append(dt_utc)
                tier_prices.setdefault((int(q), int(u)), []).append(float(p))

            per_tier: dict[tuple[int, int], list[dict[str, Any]]] = {}
            seen_batch: set[tuple[int, int, float, datetime]] = set()
            for r in item_rows:
                tkey = (r["quality"], r["upgrade"])
                nkey = (r["quality"], r["upgrade"], r["price"], r["created_at"])
                if nkey in existing_keys or nkey in seen_batch:
                    continue
                seen_batch.add(nkey)
                per_tier.setdefault(tkey, []).append(r)

            # DB-22: use the SAME admission decision as bulk_insert/_enforce_cap so a
            # row that cannot survive the cap is never offered for insertion at all
            # (no insert-then-evict churn, no pointless cache invalidation).
            for tkey, candidates in per_tier.items():
                admitted = await self._admit(
                    candidates,
                    tier_dts.get(tkey, []),
                    tier_prices.get(tkey, []),
                )
                out.extend(admitted)
        return out

    async def _tier_rows(self, item_id: str, quality: int, upgrade: int) -> list[tuple[int, float]]:
        """Tier rows as ``(id, price)``, ordered deterministically on BOTH dialects.

        DB-22: the ring buffer retains the NEWEST ``rows_per_item`` rows per tier, so
        the eviction walk always starts at the OLDEST ``created_at`` with a stable
        primary-key tie-break (``id ASC``). Without the tie-break SQLite and
        PostgreSQL may disagree about which same-timestamp row dies first, which made
        every write to a full tier pure insert-then-evict churn.
        """
        stmt = (
            select(AuctionHistoryRow.id, AuctionHistoryRow.price)
            .where(
                AuctionHistoryRow.item_id == item_id,
                AuctionHistoryRow.quality == quality,
                AuctionHistoryRow.upgrade == upgrade,
            )
            .order_by(AuctionHistoryRow.created_at.asc(), AuctionHistoryRow.id.asc())
        )
        return [(int(rid), float(price)) for rid, price in (await self.session.execute(stmt)).all()]

    async def _tier_state(self, tier_key: tuple[str, int, int]) -> list[tuple[datetime, float]]:
        """Tier rows as ``(created_at, price)``, oldest first — deterministic on both
        dialects (``created_at ASC, id ASC``), the ordering :meth:`_enforce_cap` evicts.
        """
        item_id, quality, upgrade = tier_key
        stmt = (
            select(AuctionHistoryRow.created_at, AuctionHistoryRow.price)
            .where(
                AuctionHistoryRow.item_id == item_id,
                AuctionHistoryRow.quality == quality,
                AuctionHistoryRow.upgrade == upgrade,
            )
            .order_by(AuctionHistoryRow.created_at.asc(), AuctionHistoryRow.id.asc())
        )
        return [(_to_utc(dt), float(price)) for dt, price in (await self.session.execute(stmt)).all()]

    async def _delete_ids(self, ids: Sequence[int]) -> int:
        """Delete by primary key in bind-limit-safe chunks; returns rows removed."""
        deleted = 0
        id_list = [int(i) for i in ids]
        for i in range(0, len(id_list), 500):
            chunk = id_list[i : i + 500]
            res = await self.session.execute(
                delete(AuctionHistoryRow).where(AuctionHistoryRow.id.in_(chunk))
            )
            deleted += int(getattr(res, "rowcount", 0) or 0)
        return deleted

    async def _enforce_cap(self, item_id: str, quality: int, upgrade: int) -> int:
        """Ring buffer: keep at most ``rows_per_item`` rows per (item, quality, upgrade).

        Eviction ordering (DB-22 / DB-23):

        * Gross anomalies die FIRST, but under ``cheapest_only`` only HIGH-side ones:
          a low outlier is exactly what that mode exists to keep, so it must never be
          an eviction candidate. High anomalies go cheapest-first, so the surviving
          anomaly set stays the cheapest possible.
        * Everything else is evicted strictly oldest-first (``created_at ASC``,
          ``id ASC`` tie-break) in FIFO mode, and most-expensive-first in
          ``cheapest_only`` mode. Outlier filtering for the AVERAGE computation
          (:func:`_robust_avg`) is untouched — this method decides retention only.
        """
        total = int(
            await self.session.scalar(
                select(func.count(AuctionHistoryRow.id)).where(
                    AuctionHistoryRow.item_id == item_id,
                    AuctionHistoryRow.quality == quality,
                    AuctionHistoryRow.upgrade == upgrade,
                )
            )
            or 0
        )
        excess = total - self.rows_per_item
        if excess <= 0:
            return 0
        # Deterministic oldest -> newest order on both dialects (DB-22):
        # (created_at ASC, id ASC) — the NEWEST rows are the ones retained.
        rows = await self._tier_rows(item_id, quality, upgrade)
        price_by_id = dict(rows)
        med = _median(list(price_by_id.values()))
        anomalous = [rid for rid, p in rows if _is_outlier(p, med)]
        if self.cheapest_only:
            # DB-23: EVICTION must never prefer dropping cheap rows — low-side outliers
            # are not eviction candidates at all, they are exactly what this mode keeps.
            anomalous = [rid for rid in anomalous if price_by_id[rid] > OUTLIER_HIGH_MULT * med]
        # Most expensive anomalies die first, oldest first on ties.
        anomalous.sort(key=lambda rid: (-price_by_id[rid], rid))
        doomed_anom = anomalous[:excess]
        deleted_total = await self._delete_ids(doomed_anom)
        remaining = excess - deleted_total
        if remaining <= 0:
            return deleted_total
        deleted_set = set(doomed_anom)
        survivors = max(0, self.rows_per_item - deleted_total)
        kept = [rid for rid, _ in rows if rid not in deleted_set]
        if self.cheapest_only:
            ordered = sorted(kept, key=lambda rid: (-price_by_id[rid], rid))
        else:
            ordered = kept  # already created_at ASC, id ASC == strictly oldest first
        return deleted_total + await self._delete_ids(ordered[survivors:])

    async def bulk_insert(self, rows: Sequence[dict[str, Any]]) -> int:
        ins, _ = await self.bulk_insert_net(rows)
        return ins

    async def bulk_insert_net(self, rows: Sequence[dict[str, Any]]) -> tuple[int, int]:
        if not rows:
            return 0, 0
        values: list[dict[str, Any]] = []
        tiers: set[tuple[str, int, int]] = set()
        now_utc = datetime.now(UTC)
        for r in rows:
            dt = _parse_created_at(r.get("created_at"), now_utc)
            if dt is None:
                self._inc_invalid()
                continue
            try:
                item_id = str(r["item_id"])
                quality = int(r.get("quality", 0))
                upgrade = int(r.get("upgrade", 0))
                price = float(r["price"])
                amount = int(r.get("amount", 1))
            except (KeyError, TypeError, ValueError):
                self._inc_invalid()
                continue
            if not validate_history_row(item_id, quality, upgrade, price, amount, dt):
                self._inc_invalid()
                continue
            tiers.add((item_id, quality, upgrade))
            values.append(
                {
                    "item_id": item_id,
                    "quality": quality,
                    "upgrade": upgrade,
                    "price": price,
                    "amount": max(1, amount),
                    "source": str(r.get("source", "history")),
                    "created_at": dt,
                }
            )
        if not values:
            return 0, 0
        # DB-22 Option (A): bulk_insert keeps its historical contract — every valid
        # row of the batch is inserted and _enforce_cap evicts afterwards (so an
        # oversized single batch may still churn inside itself).  The churn that made
        # a full tier permanently reject NEW regimes is eliminated by the retention
        # ordering in _enforce_cap/_admit (strictly oldest-first eviction with a
        # stable id tie-break) and by filter_new's shared admission pre-filter, which
        # scanner workers apply before calling bulk_insert_net.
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
            rc = int(getattr(res, "rowcount", 0) or 0)
            if rc > 0:
                inserted += rc
        await self.session.flush()
        evicted = 0
        for item_id, quality, upgrade in tiers:
            # Re-read tier state after the write: the admission above used the
            # pre-write snapshot, and concurrent writers may have changed it.
            evicted += await self._enforce_cap(item_id, quality, upgrade)
        return inserted, evicted

    async def sample_size(self, item_id: str, quality: int, upgrade: int) -> int:
        return (await self.sample_sizes(item_id)).get((quality, upgrade), 0)

    async def sample_sizes(
        self,
        item_id: str,
        min_created_at: datetime | None = None,
        window_days: int | None = None,
    ) -> dict[tuple[int, int], int]:
        stmt = select(
            AuctionHistoryRow.quality,
            AuctionHistoryRow.upgrade,
            func.count(AuctionHistoryRow.id),
        ).where(AuctionHistoryRow.item_id == item_id)
        if window_days:
            since = datetime.now(UTC) - timedelta(days=window_days)
            if min_created_at is not None:
                since = max(since, _to_utc(min_created_at))
            stmt = stmt.where(AuctionHistoryRow.created_at >= since)
        elif min_created_at is not None:
            stmt = stmt.where(AuctionHistoryRow.created_at >= _to_utc(min_created_at))
        stmt = stmt.group_by(AuctionHistoryRow.quality, AuctionHistoryRow.upgrade)
        rows = await self.session.execute(stmt)
        return {(int(q), int(u)): int(cnt) for q, u, cnt in rows}

    async def get_price_cache(
        self,
        item_id: str,
        window_days: int | None = None,
        fast_adapt_weight: float = 1.0,
        monotonic_min_samples: int = 0,
        min_created_at: datetime | None = None,
    ) -> dict[tuple[int, int], float]:
        """Avg prices for all (quality, upgrade) pairs of the item."""
        stmt = select(
            AuctionHistoryRow.quality,
            AuctionHistoryRow.upgrade,
            AuctionHistoryRow.price,
            AuctionHistoryRow.amount,
            AuctionHistoryRow.id,
        ).where(AuctionHistoryRow.item_id == item_id)
        if window_days:
            since = datetime.now(UTC) - timedelta(days=window_days)
            if min_created_at is not None:
                since = max(since, _to_utc(min_created_at))
            stmt = stmt.where(AuctionHistoryRow.created_at >= since)
        elif min_created_at is not None:
            stmt = stmt.where(AuctionHistoryRow.created_at >= _to_utc(min_created_at))
        stmt = stmt.order_by(AuctionHistoryRow.created_at.asc(), AuctionHistoryRow.id.asc())
        rows = (await self.session.execute(stmt)).all()
        groups: dict[tuple[int, int], list[tuple[float, int]]] = {}
        for quality, upgrade, price, amount, *_ in rows:
            key = (int(quality), int(upgrade))
            groups.setdefault(key, []).append((float(price), max(1, int(amount or 1))))
        cache: dict[tuple[int, int], float] = {}
        for key, pairs in groups.items():
            avg = _blend_recent(pairs, fast_adapt_weight)
            if avg is not None:
                cache[key] = avg

        by_quality: dict[int, dict[int, float]] = {}
        for (quality, upgrade), avg in cache.items():
            by_quality.setdefault(quality, {})[upgrade] = avg
        for quality, levels in by_quality.items():
            running: float | None = None
            ref_upgrade: int | None = None
            for upgrade in sorted(levels, reverse=True):
                avg = levels[upgrade]
                n_samples = len(groups.get((quality, upgrade), ()))
                if running is not None and avg > running:
                    orig_avg = avg
                    avg = running
                    cache[(quality, upgrade)] = avg
                    log.debug(
                        "price_cache_monotonic_clipped",
                        item_id=item_id,
                        quality=quality,
                        upgrade=upgrade,
                        before=orig_avg,
                        after=avg,
                        ref_upgrade=ref_upgrade,
                    )
                if n_samples >= monotonic_min_samples and (running is None or avg < running):
                    running = avg
                    ref_upgrade = upgrade
        return cache

    async def window_avg(
        self,
        item_id: str,
        quality: int,
        upgrade: int,
        hours: int,
        offset_hours: int = 0,
        use_robust: bool = False,
    ) -> float | None:
        """Avg over [now-offset-hours, now-offset] window."""
        now = datetime.now(UTC)
        end = now - timedelta(hours=offset_hours)
        start = end - timedelta(hours=hours)
        if use_robust:
            rows = (
                await self.session.execute(
                    select(AuctionHistoryRow.price, AuctionHistoryRow.amount).where(
                        AuctionHistoryRow.item_id == item_id,
                        AuctionHistoryRow.quality == quality,
                        AuctionHistoryRow.upgrade == upgrade,
                        AuctionHistoryRow.created_at >= start,
                        AuctionHistoryRow.created_at < end,
                    )
                )
            ).all()
            if not rows:
                return None
            prices = [float(p) for p, _ in rows]
            amounts = [max(1, int(a or 1)) for _, a in rows]
            val = _robust_avg(prices, amounts)
            return float(val) if val is not None else None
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
        self, item_id: str, quality: int, upgrade: int, hours: int, use_robust: bool = False
    ) -> float | None:
        """(max-min)/avg * 100 over the last `hours` — stabilization check."""
        now = datetime.now(UTC)
        start = now - timedelta(hours=hours)
        if use_robust:
            rows = (
                await self.session.execute(
                    select(AuctionHistoryRow.price, AuctionHistoryRow.amount).where(
                        AuctionHistoryRow.item_id == item_id,
                        AuctionHistoryRow.quality == quality,
                        AuctionHistoryRow.upgrade == upgrade,
                        AuctionHistoryRow.created_at >= start,
                    )
                )
            ).all()
            if not rows:
                return None
            pairs = _clip_gross_outliers([(float(p), max(1, int(a or 1))) for p, a in rows])
            avg = _wavg(pairs)
            if avg <= 0:
                return None
            prices = [p for p, _ in pairs]
            return (max(prices) - min(prices)) / avg * 100.0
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
        """Raw ``(sold_at, price, amount)`` sale points, oldest first."""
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

    async def prune_older_than_once(self, days: int, batch_size: int = 1000) -> int:
        cutoff = datetime.now(UTC) - timedelta(days=days)
        subq = (
            select(AuctionHistoryRow.id)
            .where(AuctionHistoryRow.created_at < cutoff)
            .limit(batch_size)
        )
        res = await self.session.execute(
            delete(AuctionHistoryRow).where(AuctionHistoryRow.id.in_(subq))
        )
        return int(getattr(res, "rowcount", 0) or 0)

    async def prune_older_than(self, days: int, batch_size: int = 1000) -> int:
        """Delete old rows in bounded batches to avoid long SQLite write locks (DB-06)."""
        cutoff = datetime.now(UTC) - timedelta(days=days)
        total = 0
        while True:
            subq = (
                select(AuctionHistoryRow.id)
                .where(AuctionHistoryRow.created_at < cutoff)
                .limit(batch_size)
            )
            res = await self.session.execute(
                delete(AuctionHistoryRow).where(AuctionHistoryRow.id.in_(subq))
            )
            deleted = int(getattr(res, "rowcount", 0) or 0)
            total += deleted
            if deleted < batch_size:
                break
            await asyncio.sleep(0)
        return total
