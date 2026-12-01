"""Deal math engine: net profit with fee, ROI, balance, projections. Race-safe writes."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, TypeVar

from database.engine import Database
from database.repositories.deals import DealConflictError, DealsRepository
from database.repositories.history import HistoryRepository

T = TypeVar("T")


def deal_net_profit(buy_price: float, sell_price: float, amount: int, fee: float) -> float:
    """(sell * (1 - fee) - buy) * amount."""
    return (sell_price * (1.0 - fee) - buy_price) * amount


def deal_roi_pct(buy_price: float, sell_price: float, fee: float) -> float:
    if buy_price <= 0:
        return 0.0
    return (sell_price * (1.0 - fee) - buy_price) / buy_price * 100.0


@dataclass
class DealsSummary:
    realized_profit: float
    roi_pct: float
    invested_open: float
    balance: float
    projected_balance: float
    open_count: int
    closed_count: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "realized_profit": round(self.realized_profit, 2),
            "roi_pct": round(self.roi_pct, 1),
            "invested_open": round(self.invested_open, 2),
            "balance": round(self.balance, 2),
            "projected_balance": round(self.projected_balance, 2),
            "open_count": self.open_count,
            "closed_count": self.closed_count,
        }


def summarize(
    deals: list[Any], fee: float, avg_prices: dict[tuple[str, int, int], float]
) -> DealsSummary:
    realized = 0.0
    invested_open = 0.0
    projected = 0.0
    spent_closed = 0.0
    open_count = closed_count = 0
    for deal in deals:
        if deal.status == "closed" and deal.sell_price is not None:
            realized += deal_net_profit(deal.buy_price, deal.sell_price, deal.amount, fee)
            spent_closed += deal.buy_price * deal.amount
            closed_count += 1
        else:
            invested_open += deal.buy_price * deal.amount
            open_count += 1
            avg = avg_prices.get((deal.item_id, deal.rarity, deal.upgrade))
            if avg is not None:
                projected += avg * (1.0 - fee) * deal.amount
            else:
                projected += deal.buy_price * deal.amount
    balance = realized - invested_open
    roi = (realized / spent_closed * 100.0) if spent_closed > 0 else 0.0
    return DealsSummary(
        realized_profit=realized,
        roi_pct=roi,
        invested_open=invested_open,
        balance=balance,
        projected_balance=balance + projected,
        open_count=open_count,
        closed_count=closed_count,
    )


class DealsEngine:
    def __init__(self, db: Database, fee: float, retries: int = 3) -> None:
        self.db = db
        self.fee = fee
        self.retries = retries

    async def _with_retry(self, fn: Callable[[], Awaitable[T]]) -> T:
        last: Exception | None = None
        for _ in range(self.retries):
            try:
                return await fn()
            except DealConflictError as exc:
                last = exc
                await asyncio.sleep(0.05)
        raise DealConflictError(str(last))

    async def close_deal(self, deal_id: int, username: str, version: int, sell_price: float) -> Any:
        async def _op() -> Any:
            async with self.db.session() as session:
                return await DealsRepository(session).close(deal_id, username, version, sell_price)

        return await self._with_retry(_op)

    async def update_deal(
        self, deal_id: int, username: str, version: int, fields: dict[str, Any]
    ) -> Any:
        async def _op() -> Any:
            async with self.db.session() as session:
                return await DealsRepository(session).update_fields(
                    deal_id, username, version, fields
                )

        return await self._with_retry(_op)

    async def summary(self, username: str, history_rows_per_item: int = 50) -> DealsSummary:
        async with self.db.session() as session:
            repo = DealsRepository(session)
            deals = await repo.list(username)
            history = HistoryRepository(session, rows_per_item=history_rows_per_item)
            avg_prices: dict[tuple[str, int, int], float] = {}
            for deal in deals:
                if deal.status != "open":
                    continue
                key = (deal.item_id, deal.rarity, deal.upgrade)
                if key not in avg_prices:
                    avg = await history.get_avg(deal.item_id, deal.rarity, deal.upgrade)
                    if avg is not None:
                        avg_prices[key] = avg
        return summarize(deals, self.fee, avg_prices)
