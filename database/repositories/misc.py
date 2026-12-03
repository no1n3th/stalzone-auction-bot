"""Misc repositories: sent lots, DLQ, config KV, flags, meta state, market, notifications."""

from __future__ import annotations

import json
from collections.abc import Iterable, Set as ABSet
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.ext.asyncio import AsyncSession

from database.orm import (
    AuditLogRow,
    ConfigRow,
    DLQRow,
    FeatureFlagRow,
    MarketSnapshotRow,
    MetaStateRow,
    NotificationRow,
    SentLotRow,
)


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


class SentLotsRepository:
    def __init__(self, session: AsyncSession, cooldown_min: int = 30) -> None:
        self.session = session
        self.cooldown_min = cooldown_min

    async def is_sent(self, signature: str) -> bool:
        row = await self.session.scalar(
            select(SentLotRow.created_at).where(SentLotRow.signature == signature)
        )
        if row is None:
            return False
        return _aware(row) > _utcnow() - timedelta(minutes=self.cooldown_min)

    async def mark_sent(self, signature: str, item_id: str, price: float) -> None:
        existing = await self.session.scalar(
            select(SentLotRow).where(SentLotRow.signature == signature)
        )
        if existing is None:
            self.session.add(SentLotRow(signature=signature, item_id=item_id, price=price))
        else:
            existing.created_at = _utcnow()
            existing.price = price
        await self.session.flush()

    async def cleanup(self, older_than_hours: int = 24) -> int:
        cutoff = _utcnow() + timedelta(seconds=1) if older_than_hours <= 0 else _utcnow() - timedelta(hours=older_than_hours)
        result = await self.session.execute(
            delete(SentLotRow).where(SentLotRow.created_at < cutoff)
        )
        return int(getattr(result, "rowcount", 0) or 0)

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
        await self.session.execute(
            delete(SentLotRow).where(
                SentLotRow.signature == signature,
                SentLotRow.created_at <= cutoff,
            )
        )
        bind = self.session.get_bind()
        name = bind.dialect.name if bind is not None else "sqlite"
        ins_fn = (postgresql if name == "postgresql" else sqlite).insert
        stmt = (
            ins_fn(SentLotRow)
            .values(signature=signature, item_id=item_id, price=float(price), created_at=now)
            .on_conflict_do_nothing(index_elements=["signature"])
        )
        res = await self.session.execute(stmt)
        return bool(res.rowcount and res.rowcount > 0)

    async def release(self, *signatures: str) -> None:
        sigs = [s for s in signatures if s]
        if sigs:
            await self.session.execute(delete(SentLotRow).where(SentLotRow.signature.in_(sigs)))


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
        bind = self.session.get_bind()
        name = bind.dialect.name if bind is not None else "sqlite"
        ins_fn = (postgresql if name == "postgresql" else sqlite).insert
        stmt = (
            ins_fn(SentLotRow)
            .values(signature=signature, item_id=item_id, price=float(price), created_at=now)
            .on_conflict_do_update(
                index_elements=["signature"],
                set_={"created_at": now, "price": float(price)},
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

    async def due(self, limit: int = 20) -> list[DLQRow]:
        rows = await self.session.scalars(
            select(DLQRow)
            .where(DLQRow.done.is_(False), DLQRow.next_retry_at <= _utcnow())
            .order_by(DLQRow.id)
            .limit(limit)
        )
        return list(rows)

    async def mark_retry(self, row_id: int, backoff_sec: float) -> None:
        await self.session.execute(
            update(DLQRow)
            .where(DLQRow.id == row_id)
            .values(
                attempts=DLQRow.attempts + 1,
                next_retry_at=_utcnow() + timedelta(seconds=backoff_sec),
            )
        )

    async def mark_done(self, row_id: int) -> None:
        await self.session.execute(
            update(DLQRow).where(DLQRow.id == row_id).values(done=True)
        )

    async def cleanup_done(self, older_than_hours: int = 48) -> int:
        cutoff = _utcnow() - timedelta(hours=older_than_hours)
        res = await self.session.execute(
            delete(DLQRow).where(DLQRow.done.is_(True), DLQRow.created_at < cutoff)
        )
        return int(getattr(res, "rowcount", 0) or 0)

    async def count_pending(self) -> int:
        return int(
            await self.session.scalar(select(func.count(DLQRow.id)).where(DLQRow.done.is_(False)))
            or 0
        )


class ConfigRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get(self, key: str, default: str | None = None) -> str | None:
        row = await self.session.get(ConfigRow, key)
        return row.value if row is not None else default

    async def set(self, key: str, value: str) -> None:
        row = await self.session.get(ConfigRow, key)
        if row is None:
            self.session.add(ConfigRow(key=key, value=value))
        else:
            row.value = value
        await self.session.flush()

    async def all(self) -> dict[str, str]:
        rows = await self.session.scalars(select(ConfigRow))
        return {r.key: r.value for r in rows}


class FeatureFlagsRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def is_enabled(self, name: str, default: bool = False) -> bool:
        row = await self.session.get(FeatureFlagRow, name)
        return row.enabled if row is not None else default

    async def set(self, name: str, enabled: bool) -> None:
        row = await self.session.get(FeatureFlagRow, name)
        if row is None:
            self.session.add(FeatureFlagRow(name=name, enabled=enabled))
        else:
            row.enabled = enabled
        await self.session.flush()

    async def all(self) -> dict[str, bool]:
        rows = await self.session.scalars(select(FeatureFlagRow))
        return {r.name: r.enabled for r in rows}


class MetaStateRepository:
    """Persistent key-value state for meta rules (invalidated groups etc.)."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get(self, key: str) -> str | None:
        row = await self.session.get(MetaStateRow, key)
        return row.value if row is not None else None

    async def set(self, key: str, value: str) -> None:
        row = await self.session.get(MetaStateRow, key)
        if row is None:
            self.session.add(MetaStateRow(key=key, value=value))
        else:
            row.value = value
        await self.session.flush()

    async def delete(self, key: str) -> None:
        await self.session.execute(delete(MetaStateRow).where(MetaStateRow.key == key))

    async def invalidated_keys(self, prefix: str = "invalid:") -> ABSet[str]:
        rows = await self.session.scalars(
            select(MetaStateRow.key).where(MetaStateRow.key.like(f"{prefix}%"))
        )
        return set(rows)


class MarketRepository:
    """Latest min-price snapshot per (item, quality, upgrade)."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def replace_for_item(self, item_id: str, snapshots: list[dict[str, Any]]) -> int:
        await self.session.execute(
            delete(MarketSnapshotRow).where(MarketSnapshotRow.item_id == item_id)
        )
        for snap in snapshots:
            self.session.add(
                MarketSnapshotRow(
                    item_id=item_id,
                    quality=int(snap.get("quality", 0)),
                    upgrade=int(snap.get("upgrade", 0)),
                    min_price=float(snap["min_price"]),
                    lots_count=int(snap.get("lots_count", 0)),
                )
            )
        await self.session.flush()
        return len(snapshots)

    async def get_price(self, item_id: str, quality: int, upgrade: int) -> float | None:
        value = await self.session.scalar(
            select(MarketSnapshotRow.min_price)
            .where(
                MarketSnapshotRow.item_id == item_id,
                MarketSnapshotRow.quality == quality,
                MarketSnapshotRow.upgrade == upgrade,
            )
            .order_by(MarketSnapshotRow.created_at.desc())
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


class AuditRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def log(self, username: str, action: str, details: str = "") -> None:
        self.session.add(AuditLogRow(username=username, action=action, details=details))
        await self.session.flush()
