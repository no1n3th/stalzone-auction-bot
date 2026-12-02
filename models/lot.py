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


class Lot(BaseModel):
    item_id: str
    lot_id: str = ""
    price: float  # buyout price, total
    start_price: float = 0.0
    amount: int = 1
    quality: int = 0  # qlt 0..5
    upgrade: int = 0  # ptn 0..15
    end_time: datetime | None = None

    @field_validator("price", "start_price")
    @classmethod
    def _non_negative(cls, v: float) -> float:
        return max(0.0, float(v))

    @field_validator("amount")
    @classmethod
    def _positive_amount(cls, v: int) -> int:
        return max(1, int(v))

    @property
    def unit_price(self) -> float:
        return self.price / self.amount

    @property
    def effective_price(self) -> float:
        return self.price

    @property
    def signature(self) -> str:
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
        """Parse one entry of GET /{region}/auction/{item}/lots."""
        extra = payload.get("additional") or {}
        return cls(
            item_id=item_id,
            lot_id=str(payload.get("id", payload.get("lotId", ""))),
            price=float(payload.get("buyoutPrice", payload.get("price", 0)) or 0),
            start_price=float(payload.get("startPrice", 0) or 0),
            amount=int(payload.get("amount", 1) or 1),
            quality=int(extra.get("qlt", payload.get("quality", 0)) or 0),
            upgrade=int(extra.get("ptn", payload.get("upgrade", 0)) or 0),
            end_time=_parse_dt(payload.get("endTime")),
        )
