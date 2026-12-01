"""Compact analytics: daily digest, trends, simple forecast (numpy in a thread)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import numpy as np
from sqlalchemy import func, select

from database.orm import AuctionHistoryRow


class AnalyticsEngine:
    def __init__(self, session_factory: Any) -> None:
        self._session_factory = session_factory

    async def daily_digest(self, item_id: str | None = None) -> dict[str, Any]:
        async with self._session_factory() as session:
            since = datetime.now(UTC) - timedelta(hours=24)
            stmt = select(
                AuctionHistoryRow.item_id,
                func.count(AuctionHistoryRow.id),
                func.avg(AuctionHistoryRow.price),
                func.min(AuctionHistoryRow.price),
                func.max(AuctionHistoryRow.price),
            ).where(AuctionHistoryRow.created_at >= since)
            if item_id:
                stmt = stmt.where(AuctionHistoryRow.item_id == item_id)
            stmt = stmt.group_by(AuctionHistoryRow.item_id)
            rows = (await session.execute(stmt)).all()
            return {
                "since": since.isoformat(),
                "items": [
                    {
                        "item_id": r[0],
                        "sales": int(r[1]),
                        "avg_price": round(float(r[2]), 2) if r[2] else None,
                        "min_price": float(r[3]) if r[3] is not None else None,
                        "max_price": float(r[4]) if r[4] is not None else None,
                    }
                    for r in rows
                ],
            }

    async def trends(self, item_id: str, days: int = 7) -> dict[str, Any]:
        async with self._session_factory() as session:
            now = datetime.now(UTC)
            cur_since = now - timedelta(days=days)
            prev_since = now - timedelta(days=days * 2)
            cur = await session.scalar(
                select(func.avg(AuctionHistoryRow.price)).where(
                    AuctionHistoryRow.item_id == item_id,
                    AuctionHistoryRow.created_at >= cur_since,
                )
            )
            prev = await session.scalar(
                select(func.avg(AuctionHistoryRow.price)).where(
                    AuctionHistoryRow.item_id == item_id,
                    AuctionHistoryRow.created_at >= prev_since,
                    AuctionHistoryRow.created_at < cur_since,
                )
            )
            change = None
            if cur and prev:
                change = round((float(cur) - float(prev)) / float(prev) * 100.0, 1)
            return {
                "item_id": item_id,
                "window_days": days,
                "avg_now": round(float(cur), 2) if cur else None,
                "avg_prev": round(float(prev), 2) if prev else None,
                "change_pct": change,
            }

    async def forecast_price(self, prices: list[float], steps: int = 3) -> list[float]:
        """Linear trend forecast; numpy polyfit runs in a thread (blocking call)."""
        if len(prices) < 3:
            return []

        def _fit() -> list[float]:
            x = np.arange(len(prices), dtype=float)
            coeffs = np.polyfit(x, np.asarray(prices, dtype=float), deg=1)
            future_x = np.arange(len(prices), len(prices) + steps, dtype=float)
            return [float(np.polyval(coeffs, fx)) for fx in future_x]

        return await asyncio.to_thread(_fit)
