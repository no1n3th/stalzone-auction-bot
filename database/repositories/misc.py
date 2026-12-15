"""Misc repositories: sent lots, DLQ, meta state, market, notifications."""

from __future__ import annotations

import json
from collections.abc import Iterable, Sequence
from collections.abc import Set as ABSet
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import and_, delete, false, func, or_, select, true, update
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.ext.asyncio import AsyncSession

from database.orm import (
    DLQRow,
    MarketSnapshotRow,
    MetaStateRow,
    NotificationRow,
    SentLotRow,
)
from utils.logging_config import mask_url_credentials


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _dialect_insert(session: AsyncSession) -> Any:
    bind = session.get_bind()
    name = bind.dialect.name if bind is not None else "sqlite"
    return (postgresql if name == "postgresql" else sqlite).insert


def _like_pattern(prefix: str) -> str:
    r"""Escape LIKE wildcards so ``prefix`` matches literally.

    Rule (identical on SQLite and PostgreSQL): ``\``, ``%`` and ``_`` in the
    caller's prefix are backslash-escaped and every query using this helper
    passes ``escape="\\"`` explicitly — unescaped, ``invalid_`` wrongly matched
    ``invalidXx`` because ``_`` is a single-character wildcard.  Case rule:
    matching stays case-sensitive on both dialects (keys are machine-generated
    ASCII-lowercase ids/hashes; SQLite uses BINARY collation for TEXT and PG
    compares with C-collation semantics), so no ``LOWER()`` wrapper is applied.
    """
    escaped = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"{escaped}%"


class SentLotsRepository:
    def __init__(self, session: AsyncSession, cooldown_min: int = 30) -> None:
        self.session = session
        self.cooldown_min = cooldown_min

    async def cleanup(self, older_than_hours: int = 48) -> int:
        cutoff = (
            _utcnow() + timedelta(seconds=1)
            if older_than_hours <= 0
            else _utcnow() - timedelta(hours=older_than_hours)
        )
        result = await self.session.execute(
            delete(SentLotRow).where(SentLotRow.created_at < cutoff)
        )
        return int(getattr(result, "rowcount", 0) or 0)

    async def release(self, *signatures: str) -> None:
        sigs = [s for s in signatures if s]
        if sigs:
            await self.session.execute(delete(SentLotRow).where(SentLotRow.signature.in_(sigs)))

    async def mark_published(self, *signatures: str) -> None:
        """Record that notifications for claimed signatures were published."""
        sigs = [s for s in signatures if s]
        if sigs:
            await self.session.execute(
                update(SentLotRow)
                .where(SentLotRow.signature.in_(sigs))
                .values(published_at=_utcnow())
            )

    async def mark_queued(self, *signatures: str) -> None:
        """Confirm that notifications for claimed signatures were enqueued (DB-21)."""
        sigs = [s for s in signatures if s]
        if sigs:
            await self.session.execute(
                update(SentLotRow).where(SentLotRow.signature.in_(sigs)).values(queued_at=_utcnow())
            )

    async def release_unconfirmed(self, older_than_sec: int = 0) -> int:
        """Release stale claims that crashed before publish or enqueue confirmation.

        DB-24: ``older_than_sec <= 0`` releases ALL unconfirmed claims regardless
        of age — this is the startup path, where a fast restart must not keep
        last-minute claims suppressed for a full cooldown.  A positive value
        keeps the separate age-based runtime sweep semantics.  Confirmed claims
        (``queued_at`` or ``published_at`` set) are never touched.
        """
        conds: list[Any] = [
            SentLotRow.queued_at.is_(None),
            SentLotRow.published_at.is_(None),
        ]
        if older_than_sec > 0:
            cutoff = _utcnow() - timedelta(seconds=older_than_sec)
            conds.append(SentLotRow.created_at < cutoff)
        res = await self.session.execute(delete(SentLotRow).where(*conds))
        return int(getattr(res, "rowcount", 0) or 0)

    async def sent_set(self, signatures: Iterable[str]) -> set[str]:
        uniq = list({s for s in signatures if s})
        if not uniq:
            return set()
        cutoff = _utcnow() - timedelta(minutes=self.cooldown_min)
        found: set[str] = set()
        for i in range(0, len(uniq), 500):
            chunk = uniq[i : i + 500]
            rows = await self.session.scalars(
                select(SentLotRow.signature).where(
                    SentLotRow.signature.in_(chunk),
                    SentLotRow.created_at > cutoff,
                )
            )
            found.update(rows)
        return found

    async def try_claim(self, signature: str, item_id: str, price: float) -> bool:
        now = _utcnow()
        cutoff = now - timedelta(minutes=self.cooldown_min)
        ins_fn = _dialect_insert(self.session)
        stmt = (
            ins_fn(SentLotRow)
            .values(
                signature=signature,
                item_id=item_id,
                price=float(price),
                created_at=now,
                queued_at=None,
                published_at=None,
            )
            .on_conflict_do_update(
                index_elements=["signature"],
                set_={
                    "created_at": now,
                    "price": float(price),
                    "queued_at": None,
                    "published_at": None,
                },
                where=SentLotRow.created_at <= cutoff,
            )
            .returning(SentLotRow.id)
        )
        res = await self.session.execute(stmt)
        return res.first() is not None


class DLQRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def add(self, channel: str, payload: dict[str, Any]) -> DLQRow:
        """Store a failed payload; ``channel`` is the notifier id (discord/telegram)."""
        row = DLQRow(channel=channel, payload=json.dumps(payload, ensure_ascii=False))
        self.session.add(row)
        await self.session.flush()
        return row

    async def due(
        self,
        limit: int = 20,
        channels: Sequence[str] | None = None,
        lease_sec: int = 300,
    ) -> list[DLQRow]:
        if channels is not None and len(channels) == 0:
            return []
        now = _utcnow()
        lease_until = now + timedelta(seconds=lease_sec)
        conds = [
            DLQRow.done == false(),
            DLQRow.status == "pending",
            DLQRow.next_retry_at <= now,
            or_(DLQRow.locked_until.is_(None), DLQRow.locked_until < now),
        ]
        if channels is not None:
            conds.append(DLQRow.channel.in_(list(channels)))

        bind = self.session.get_bind()
        dialect_name = bind.dialect.name if bind is not None else "sqlite"

        if dialect_name == "postgresql":
            stmt = (
                select(DLQRow)
                .where(*conds)
                .order_by(DLQRow.id)
                .limit(limit)
                .with_for_update(skip_locked=True)
            )
            rows = list((await self.session.scalars(stmt)).all())
            for r in rows:
                r.locked_until = lease_until
            await self.session.flush()
            return rows

        subq = select(DLQRow.id).where(*conds).order_by(DLQRow.id).limit(limit)
        upd = (
            update(DLQRow)
            .where(
                DLQRow.id.in_(subq),
                or_(DLQRow.locked_until.is_(None), DLQRow.locked_until < now),
            )
            .values(locked_until=lease_until)
            .returning(DLQRow.id)
        )
        claimed_ids = list((await self.session.scalars(upd)).all())
        if not claimed_ids:
            return []
        rows = list(
            (
                await self.session.scalars(
                    select(DLQRow).where(DLQRow.id.in_(claimed_ids)).order_by(DLQRow.id)
                )
            ).all()
        )
        return rows

    async def mark_retry(
        self,
        row_id: int,
        backoff_sec: float,
        payload: dict[str, Any] | None = None,
        last_error: str | None = None,
    ) -> None:
        values: dict[str, Any] = {
            "attempts": DLQRow.attempts + 1,
            "next_retry_at": _utcnow() + timedelta(seconds=backoff_sec),
            "locked_until": None,
        }
        if payload is not None:
            values["payload"] = json.dumps(payload, ensure_ascii=False)
        if last_error is not None:
            values["last_error"] = mask_url_credentials(str(last_error))[:500]
        await self.session.execute(update(DLQRow).where(DLQRow.id == row_id).values(**values))

    async def mark_done(self, row_id: int) -> None:
        await self.session.execute(
            update(DLQRow).where(DLQRow.id == row_id).values(done=True, locked_until=None)
        )

    async def mark_dead(self, row_id: int, last_error: str = "") -> None:
        values: dict[str, Any] = {
            "status": "dead",
            "done": True,
            "locked_until": None,
            "dead_at": _utcnow(),
        }
        if last_error:
            values["last_error"] = mask_url_credentials(str(last_error))[:500]
        await self.session.execute(update(DLQRow).where(DLQRow.id == row_id).values(**values))

    async def cleanup_done(self, older_than_hours: int = 48) -> int:
        cutoff = _utcnow() - timedelta(hours=older_than_hours)
        res = await self.session.execute(
            delete(DLQRow).where(
                DLQRow.done == true(),
                DLQRow.status != "dead",
                DLQRow.created_at < cutoff,
            )
        )
        return int(getattr(res, "rowcount", 0) or 0)

    async def prune_orphan_pending(
        self, active_channels: Sequence[str], older_than_days: int = 7
    ) -> int:
        cutoff = _utcnow() - timedelta(days=older_than_days)
        active = list(active_channels)
        conds = [DLQRow.done == false(), DLQRow.status == "pending", DLQRow.created_at < cutoff]
        if active:
            conds.append(~DLQRow.channel.in_(active))
        res = await self.session.execute(
            update(DLQRow)
            .where(*conds)
            .values(
                status="dead",
                done=True,
                locked_until=None,
                dead_at=_utcnow(),
                last_error="channel_disabled_retention",
            )
        )
        return int(getattr(res, "rowcount", 0) or 0)

    async def cleanup_dead(self, older_than_days: int = 14) -> int:
        cutoff = _utcnow() - timedelta(days=older_than_days)
        res = await self.session.execute(
            delete(DLQRow).where(
                DLQRow.status == "dead", func.coalesce(DLQRow.dead_at, DLQRow.created_at) < cutoff
            )
        )
        return int(getattr(res, "rowcount", 0) or 0)

    async def count_pending(self) -> int:
        return int(
            await self.session.scalar(
                select(func.count(DLQRow.id)).where(
                    DLQRow.done == false(), DLQRow.status == "pending"
                )
            )
            or 0
        )

    async def count_dead(self) -> int:
        return int(
            await self.session.scalar(select(func.count(DLQRow.id)).where(DLQRow.status == "dead"))
            or 0
        )


class MetaStateRepository:
    """Persistent key-value state for meta rules (invalidated groups, cooldowns)."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get(self, key: str) -> str | None:
        row = await self.session.get(MetaStateRow, key)
        return row.value if row is not None else None

    async def set(self, key: str, value: str) -> None:
        # DB-27: atomic dialect-aware upsert.  The old get-then-add raced on PG:
        # a concurrent insert raised IntegrityError and rolled back the CALLER's
        # transaction.  ON CONFLICT (key) DO UPDATE keeps signature/return intact.
        stmt = _dialect_insert(self.session)(MetaStateRow).values(key=key, value=value)
        stmt = stmt.on_conflict_do_update(
            index_elements=["key"],
            set_={"value": stmt.excluded.value, "updated_at": _utcnow()},
        )
        await self.session.execute(stmt)

    async def delete(self, key: str) -> None:
        await self.session.execute(delete(MetaStateRow).where(MetaStateRow.key == key))

    async def prune_prefix_older_than(self, prefix: str, older_than_minutes: int) -> int:
        cutoff = _utcnow() - timedelta(minutes=older_than_minutes)
        res = await self.session.execute(
            delete(MetaStateRow).where(
                MetaStateRow.key.like(_like_pattern(prefix), escape="\\"),
                MetaStateRow.updated_at < cutoff,
            )
        )
        return int(getattr(res, "rowcount", 0) or 0)

    async def invalidated_keys(self, prefix: str = "invalid:") -> ABSet[str]:
        # DB-28: escape `_`/`%` via _like_pattern + explicit ESCAPE so a literal
        # underscore in the prefix cannot match an arbitrary character.
        rows = await self.session.scalars(
            select(MetaStateRow.key).where(
                MetaStateRow.key.like(_like_pattern(prefix), escape="\\")
            )
        )
        return set(rows)


class MarketRepository:
    """Latest min-price snapshot per (item, quality, upgrade)."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def replace_for_item(self, item_id: str, snapshots: list[dict[str, Any]]) -> int:
        if not snapshots:
            await self.session.execute(
                delete(MarketSnapshotRow).where(MarketSnapshotRow.item_id == item_id)
            )
            return 0
        now = _utcnow()
        by_tier: dict[tuple[int, int], dict[str, Any]] = {}
        for snap in snapshots:
            q = int(snap.get("quality", 0))
            u = int(snap.get("upgrade", 0))
            by_tier[(q, u)] = {
                "item_id": item_id,
                "quality": q,
                "upgrade": u,
                "min_price": float(snap["min_price"]),
                "lots_count": int(snap.get("lots_count", 0)),
                "created_at": now,
            }
        values = list(by_tier.values())
        ins_fn = _dialect_insert(self.session)
        stmt = ins_fn(MarketSnapshotRow).values(values)
        stmt = stmt.on_conflict_do_update(
            index_elements=["item_id", "quality", "upgrade"],
            set_={
                "min_price": stmt.excluded.min_price,
                "lots_count": stmt.excluded.lots_count,
                "created_at": stmt.excluded.created_at,
            },
        )
        await self.session.execute(stmt)
        keep_clauses = [
            and_(MarketSnapshotRow.quality == q, MarketSnapshotRow.upgrade == u)
            for (q, u) in by_tier
        ]
        await self.session.execute(
            delete(MarketSnapshotRow).where(
                MarketSnapshotRow.item_id == item_id,
                ~or_(*keep_clauses),
            )
        )
        return len(values)

    async def get_price(self, item_id: str, quality: int, upgrade: int) -> float | None:
        value = await self.session.scalar(
            select(MarketSnapshotRow.min_price)
            .where(
                MarketSnapshotRow.item_id == item_id,
                MarketSnapshotRow.quality == quality,
                MarketSnapshotRow.upgrade == upgrade,
            )
            .limit(1)
        )
        return float(value) if value is not None else None

    async def all_for_item(self, item_id: str) -> list[MarketSnapshotRow]:
        rows = await self.session.scalars(
            select(MarketSnapshotRow).where(MarketSnapshotRow.item_id == item_id)
        )
        return list(rows)


class NotificationsRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def add(self, event_type: str, item_id: str, payload: dict[str, Any]) -> NotificationRow:
        row = NotificationRow(
            event_type=event_type,
            item_id=item_id,
            payload=json.dumps(payload, ensure_ascii=False),
        )
        self.session.add(row)
        await self.session.flush()
        return row

    async def recent(self, limit: int = 50, event_type: str | None = None) -> list[NotificationRow]:
        stmt = select(NotificationRow).order_by(NotificationRow.id.desc()).limit(limit)
        if event_type:
            stmt = stmt.where(NotificationRow.event_type == event_type)
        rows = await self.session.scalars(stmt)
        return list(rows)

    async def count_since(self, event_type: str, item_id: str, minutes: int) -> int:
        cutoff = _utcnow() - timedelta(minutes=minutes)
        return int(
            await self.session.scalar(
                select(func.count(NotificationRow.id)).where(
                    NotificationRow.event_type == event_type,
                    NotificationRow.item_id == item_id,
                    NotificationRow.created_at >= cutoff,
                )
            )
            or 0
        )

    async def cleanup(self, older_than_days: int = 30) -> int:
        cutoff = _utcnow() - timedelta(days=older_than_days)
        res = await self.session.execute(
            delete(NotificationRow).where(NotificationRow.created_at < cutoff)
        )

        return int(getattr(res, "rowcount", 0) or 0)
