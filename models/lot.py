"""Auction lot model (parsed from Stalcraft API payloads)."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, field_validator


def _parse_dt(value: Any) -> datetime | None:
    if not value:
        return None
    if isinstance(value, datetime):
        return value
    try:
        text = str(value).replace("Z", "+00:00")
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def parse_ptn(value: Any) -> int | None:
    """Strict EXBO ``additional.ptn`` (sharpening level) parser.

    Stock items either omit ``ptn`` entirely (``None``) or carry exactly
    ``0`` — both mean "no sharpening" and parse to ``0``.  A present value
    must be an integer in ``0..15``; anything non-numeric or out of range
    returns ``None`` as an INVALID marker.  Callers must then DROP the
    record (never silently coerce it to +0): foreign garbage must not
    pollute the stock sale history (live bug: junk ``ptn`` values landed in
    the (+0) ring buffer and skewed the baseline average).
    """
    if value is None:
        return 0
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if 0 <= value <= 15 else None
    text = str(value).strip()
    if not text:
        return 0
    try:
        num = int(text)
    except (TypeError, ValueError):
        # tolerate float-ish spellings like "3.0", reject everything else
        try:
            fl = float(text)
        except (TypeError, ValueError):
            return None
        if not fl.is_integer():
            return None
        num = int(fl)
    return num if 0 <= num <= 15 else None


class Lot(BaseModel):
    item_id: str
    lot_id: str = ""
    price: float  # buyout price, total
    start_price: float = 0.0
    amount: int = 1
    quality: int = 0  # qlt 0..5
    upgrade: int = 0  # ptn 0..15
    start_time: datetime | None = None
    end_time: datetime | None = None

    @field_validator("price", "start_price")
    @classmethod
    def _non_negative(cls, v: float) -> float:
        return max(0.0, float(v))

    @field_validator("amount")
    @classmethod
    def _positive_amount(cls, v: int) -> int:
        return max(1, int(v))

    @field_validator("quality")
    @classmethod
    def _quality_range(cls, v: int) -> int:
        q = int(v)
        if not (0 <= q <= 5):
            raise ValueError(f"quality must be in 0..5, got {q}")
        return q

    @property
    def unit_price(self) -> float:
        return self.price / self.amount

    @property
    def effective_price(self) -> float:
        return self.price

    @property
    def duration_hours(self) -> float | None:
        if self.start_time is None or self.end_time is None:
            return None
        start = self.start_time if self.start_time.tzinfo else self.start_time.replace(tzinfo=UTC)
        end = self.end_time if self.end_time.tzinfo else self.end_time.replace(tzinfo=UTC)
        return (end - start).total_seconds() / 3600.0

    def is_valid_duration(
        self,
        allowed_hours: tuple[float, ...] = (6.0, 12.0, 24.0, 48.0),
        tolerance_hours: float = 0.1,
    ) -> bool:
        hours = self.duration_hours
        if hours is None:
            return True
        return any(abs(hours - allowed) <= tolerance_hours for allowed in allowed_hours)

    @property
    def has_valid_duration(self) -> bool:
        return self.is_valid_duration()

    @property
    def signature(self) -> str:
        start_bucket = (
            int(
                (
                    self.start_time
                    if self.start_time.tzinfo
                    else self.start_time.replace(tzinfo=UTC)
                ).timestamp()
            )
            // 60
            if self.start_time is not None
            else 0
        )
        end_bucket = (
            int(
                (
                    self.end_time if self.end_time.tzinfo else self.end_time.replace(tzinfo=UTC)
                ).timestamp()
            )
            // 60
            if self.end_time is not None
            else 0
        )
        raw = (
            f"{self.item_id}:{self.quality}:{self.upgrade}:"
            f"{round(self.price)}:{self.amount}:{start_bucket}:{end_bucket}"
        )
        return hashlib.sha256(raw.encode()).hexdigest()[:32]

    @property
    def legacy_signature(self) -> str:
        raw = (
            f"{self.item_id}:{self.quality}:{self.upgrade}:{self.price}:{self.amount}:{self.lot_id}"
        )
        return hashlib.sha256(raw.encode()).hexdigest()[:32]

    @property
    def content_signature(self) -> str:
        """Content dedup key: ``(item_id, quality, upgrade, round(price))``.

        Ignores ``lot_id`` / ``amount`` so the very same listing re-posted a
        minute later under a new lot id is recognised as a duplicate and
        suppressed for the whole notification cooldown window (anti-spam).
        """
        raw = f"c:{self.item_id}:{self.quality}:{self.upgrade}:{round(self.price)}"
        return hashlib.sha256(raw.encode()).hexdigest()[:32]

    @property
    def is_expired(self) -> bool:
        if self.end_time is None:
            return False
        end = self.end_time
        if end.tzinfo is None:
            end = end.replace(tzinfo=UTC)
        return end <= datetime.now(UTC)

    @classmethod
    def from_api(cls, item_id: str, payload: dict[str, Any]) -> Lot:
        """Parse one entry of GET /{region}/auction/{item}/lots.

        ``additional.ptn`` is parsed STRICTLY (:func:`parse_ptn`): missing or
        ``0`` means stock; a non-numeric / out-of-range (not ``0..15``) value
        raises :class:`ValueError` so the caller drops the lot entirely — it
        must never be silently coerced to +0 and leak into the wrong group.
        """
        extra = payload.get("additional") or {}
        raw_ptn = extra["ptn"] if "ptn" in extra else payload.get("upgrade")
        upgrade = parse_ptn(raw_ptn)
        if upgrade is None:
            raise ValueError(f"invalid ptn value: {raw_ptn!r}")
        lot = cls(
            item_id=item_id,
            lot_id=str(payload.get("id", payload.get("lotId", ""))),
            price=float(payload.get("buyoutPrice", payload.get("price", 0)) or 0),
            start_price=float(payload.get("startPrice", 0) or 0),
            amount=int(payload.get("amount", 1) or 1),
            quality=int(extra.get("qlt", payload.get("quality", 0)) or 0),
            upgrade=upgrade,
            start_time=_parse_dt(payload.get("startTime")),
            end_time=_parse_dt(payload.get("endTime")),
        )
        return lot
