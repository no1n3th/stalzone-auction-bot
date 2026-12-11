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
    MetaData,
    String,
    Text,
    TypeDecorator,
    UniqueConstraint,
    false,
    func,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

BigId = BigInteger().with_variant(Integer, "sqlite")

NAMING_CONVENTION: dict[str, str] = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


def utcnow() -> datetime:
    return datetime.now(UTC)


class UTCDateTime(TypeDecorator[datetime]):
    """Stores timezone-aware UTC datetimes consistently across SQLite and PostgreSQL."""

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: object) -> datetime | None:
        if value is None:
            return None
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)

    def process_result_value(self, value: datetime | None, dialect: object) -> datetime | None:
        if value is None:
            return None
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), default=utcnow, server_default=func.now()
    )


class AuctionHistoryRow(Base, TimestampMixin):
    """Sale history ring-buffer row.

    Note (DB-17): The bot tracks only artifacts (stack amount is always 1),
    so the natural uniqueness key omits ``amount``.
    """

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
    quality: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    upgrade: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    price: Mapped[float] = mapped_column(Float)
    amount: Mapped[int] = mapped_column(Integer, default=1, server_default=text("1"))
    source: Mapped[str] = mapped_column(
        String(16), default="history", server_default=text("'history'")
    )


class SentLotRow(Base, TimestampMixin):
    __tablename__ = "sent_lots"

    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    signature: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    item_id: Mapped[str] = mapped_column(String(32), index=True)
    price: Mapped[float] = mapped_column(Float)
    queued_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True, default=None)
    published_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime(), nullable=True, default=None
    )


class DLQRow(Base, TimestampMixin):
    __tablename__ = "dlq"
    __table_args__ = (
        Index(
            "ix_dlq_due",
            "next_retry_at",
            sqlite_where=text("done = 0"),
            postgresql_where=text("done = false"),
        ),
    )

    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    channel: Mapped[str] = mapped_column(
        String(32), default="discord", server_default=text("'discord'")
    )
    payload: Mapped[str] = mapped_column(Text)
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    next_retry_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), default=utcnow, server_default=func.now()
    )
    done: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    status: Mapped[str] = mapped_column(
        String(16), default="pending", server_default=text("'pending'")
    )
    locked_until: Mapped[datetime | None] = mapped_column(
        UTCDateTime(), nullable=True, default=None
    )
    last_error: Mapped[str] = mapped_column(String(500), default="", server_default=text("''"))
    dead_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True, default=None)


class MarketSnapshotRow(Base, TimestampMixin):
    __tablename__ = "market_snapshots"
    __table_args__ = (
        Index("ix_market_item_q_u", "item_id", "quality", "upgrade"),
        UniqueConstraint("item_id", "quality", "upgrade", name="uq_market_snapshots_item_q_u"),
    )

    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    item_id: Mapped[str] = mapped_column(String(32))
    quality: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    upgrade: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    min_price: Mapped[float] = mapped_column(Float)
    lots_count: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))


class NotificationRow(Base, TimestampMixin):
    __tablename__ = "notifications"
    __table_args__ = (
        Index("ix_notifications_type", "event_type", "created_at"),
        Index("ix_notifications_created_at", "created_at"),
    )

    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    event_type: Mapped[str] = mapped_column(String(32))
    item_id: Mapped[str] = mapped_column(String(32), default="", server_default=text("''"))
    payload: Mapped[str] = mapped_column(Text, default="{}", server_default=text("'{}'"))


class TelegramSubscriberRow(Base):
    """Chat ids subscribed to Telegram broadcasts via /subscribe <secret>."""

    __tablename__ = "telegram_subscribers"

    chat_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    username: Mapped[str] = mapped_column(String(64), default="", server_default=text("''"))
    subscribed_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), default=utcnow, server_default=func.now()
    )


class MetaStateRow(Base):
    __tablename__ = "meta_state"

    key: Mapped[str] = mapped_column(String(192), primary_key=True)
    value: Mapped[str] = mapped_column(Text, default="", server_default=text("''"))
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), default=utcnow, onupdate=utcnow, server_default=func.now()
    )


class SubscribeAttemptRow(Base):
    """Failed /subscribe attempts per user/chat for restart-safe rate limiting (F-30)."""

    __tablename__ = "subscribe_attempts"
    __table_args__ = (Index("ix_subscribe_attempts_chat_ts", "chat_id", "ts"),)

    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    chat_id: Mapped[int] = mapped_column(BigInteger)
    ts: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow, server_default=func.now())
