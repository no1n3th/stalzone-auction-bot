"""SQLAlchemy 2.0 ORM models (async, dual-dialect: asyncpg / aiosqlite)."""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    Index,
    Integer,
    String,
    Text,
    TypeDecorator,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

BigId = BigInteger().with_variant(Integer, "sqlite")


def utcnow() -> datetime:
    return datetime.now(UTC)


class UTCDateTime(TypeDecorator):
    """Stores timezone-aware UTC datetimes consistently across SQLite and PostgreSQL."""

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect):
        if value is None:
            return None
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)

    def process_result_value(self, value: datetime | None, dialect):
        if value is None:
            return None
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


class Base(DeclarativeBase):
    pass


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)


class AuctionHistoryRow(Base, TimestampMixin):
    __tablename__ = "auction_history"
    __table_args__ = (
        Index("ix_history_item_q_u", "item_id", "quality", "upgrade", "created_at"),
        UniqueConstraint(
            "item_id", "quality", "upgrade", "created_at", "price", name="uq_history_sale"
        ),
        Index("ix_history_created_at", "created_at"),
        CheckConstraint("price > 0 AND price <= 10000000000", name="ck_history_price_range"),
        CheckConstraint("amount >= 1", name="ck_history_amount_pos"),
        CheckConstraint("quality >= 0 AND quality <= 5", name="ck_history_quality_range"),
        CheckConstraint("upgrade >= 0 AND upgrade <= 15", name="ck_history_upgrade_range"),
    )

    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    item_id: Mapped[str] = mapped_column(String(32))
    quality: Mapped[int] = mapped_column(Integer, default=0)
    upgrade: Mapped[int] = mapped_column(Integer, default=0)
    price: Mapped[float] = mapped_column(Float)
    amount: Mapped[int] = mapped_column(Integer, default=1)
    source: Mapped[str] = mapped_column(String(16), default="history")  # history|sale


class DailyRollupRow(Base):
    __tablename__ = "daily_rollup"
    __table_args__ = (UniqueConstraint("day", "item_id", "quality", "upgrade"),)

    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    day: Mapped[str] = mapped_column(String(10))  # YYYY-MM-DD (UTC)
    item_id: Mapped[str] = mapped_column(String(32))
    quality: Mapped[int] = mapped_column(Integer, default=0)
    upgrade: Mapped[int] = mapped_column(Integer, default=0)
    avg_price: Mapped[float] = mapped_column(Float)
    min_price: Mapped[float] = mapped_column(Float)
    max_price: Mapped[float] = mapped_column(Float)
    volume: Mapped[int] = mapped_column(Integer, default=0)


class SentLotRow(Base, TimestampMixin):
    __tablename__ = "sent_lots"

    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    signature: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    item_id: Mapped[str] = mapped_column(String(32), index=True)
    price: Mapped[float] = mapped_column(Float)


class DLQRow(Base, TimestampMixin):
    __tablename__ = "dlq"
    __table_args__ = (Index("ix_dlq_due", "next_retry_at"),)

    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    channel: Mapped[str] = mapped_column(String(32), default="discord")
    payload: Mapped[str] = mapped_column(Text)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    next_retry_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    done: Mapped[bool] = mapped_column(Boolean, default=False)


class ConfigRow(Base):
    __tablename__ = "config_kv"

    key: Mapped[str] = mapped_column(String(128), primary_key=True)
    value: Mapped[str] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow, onupdate=utcnow)


class AuditLogRow(Base, TimestampMixin):
    __tablename__ = "audit_log"

    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String(64), index=True)
    action: Mapped[str] = mapped_column(String(64))
    details: Mapped[str] = mapped_column(Text, default="")


class FeatureFlagRow(Base):
    __tablename__ = "feature_flags"

    name: Mapped[str] = mapped_column(String(64), primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)


class MarketSnapshotRow(Base, TimestampMixin):
    __tablename__ = "market_snapshots"
    __table_args__ = (Index("ix_market_item_q_u", "item_id", "quality", "upgrade"),)

    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    item_id: Mapped[str] = mapped_column(String(32))
    quality: Mapped[int] = mapped_column(Integer, default=0)
    upgrade: Mapped[int] = mapped_column(Integer, default=0)
    min_price: Mapped[float] = mapped_column(Float)
    lots_count: Mapped[int] = mapped_column(Integer, default=0)


class NotificationRow(Base, TimestampMixin):
    __tablename__ = "notifications"
    __table_args__ = (Index("ix_notifications_type", "event_type", "created_at"),)

    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    event_type: Mapped[str] = mapped_column(String(32))
    item_id: Mapped[str] = mapped_column(String(32), default="")
    payload: Mapped[str] = mapped_column(Text, default="{}")


class TelegramSubscriberRow(Base):
    """Chat ids subscribed to Telegram broadcasts via /subscribe <secret>."""

    __tablename__ = "telegram_subscribers"

    chat_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    username: Mapped[str] = mapped_column(String(64), default="")
    subscribed_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)


class MetaStateRow(Base):
    __tablename__ = "meta_state"

    key: Mapped[str] = mapped_column(String(192), primary_key=True)  # e.g. invalid:y5vw:4:0
    value: Mapped[str] = mapped_column(Text, default="")
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow, onupdate=utcnow)
