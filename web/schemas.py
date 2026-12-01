"""Pydantic schemas for the whole REST API (OpenAPI autogen)."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field


# ---------- auth ----------
class RegisterRequest(BaseModel):
    username: str = Field(min_length=3, max_length=64)
    password: str = Field(min_length=6, max_length=256)


class LoginRequest(BaseModel):
    username: str
    password: str


class UserResponse(BaseModel):
    username: str
    is_admin: bool


# ---------- deals ----------
class DealCreate(BaseModel):
    item_id: str
    rarity: int = Field(ge=0, le=6, default=0)
    upgrade: int = Field(ge=0, le=15, default=0)
    amount: int = Field(ge=1, default=1)
    buy_price: float = Field(ge=0)
    note: str = ""


class DealUpdate(BaseModel):
    version: int
    item_id: str | None = None
    rarity: int | None = Field(default=None, ge=0, le=6)
    upgrade: int | None = Field(default=None, ge=0, le=15)
    amount: int | None = Field(default=None, ge=1)
    buy_price: float | None = Field(default=None, ge=0)
    note: str | None = None


class DealClose(BaseModel):
    version: int
    sell_price: float = Field(ge=0)


class DealResponse(BaseModel):
    id: int
    item_id: str
    rarity: int
    upgrade: int
    amount: int
    buy_price: float
    sell_price: float | None
    status: str
    note: str
    created_at: datetime
    closed_at: datetime | None
    version: int
    net_profit: float | None = None
    roi_pct: float | None = None


class DealsSummaryResponse(BaseModel):
    realized_profit: float
    roi_pct: float
    invested_open: float
    balance: float
    projected_balance: float
    open_count: int
    closed_count: int


# ---------- market ----------
class MarketPriceResponse(BaseModel):
    item_id: str
    quality: int
    upgrade: int
    min_price: float | None


class ArtifactResponse(BaseModel):
    item_id: str
    name: str
    category: str
    min_quality: int | None
    upgrades: list[int]
    profit_threshold_pct: float | None


class DailyPricePoint(BaseModel):
    day: str
    avg_price: float
    volume: int


class ItemSearchResult(BaseModel):
    item_id: str
    name: str


# ---------- feed ----------
class NotificationResponse(BaseModel):
    id: int
    event_type: str
    item_id: str
    payload: dict[str, Any]
    created_at: datetime


# ---------- admin ----------
class ConfigSetRequest(BaseModel):
    value: str


class FlagSetRequest(BaseModel):
    enabled: bool


class AdminStatsResponse(BaseModel):
    history_rows: int
    history_items: int
    dlq_pending: int
    users: int
    deals: int
    ws_clients: int
    metrics: dict[str, float]


class HealthResponse(BaseModel):
    status: str
    version: str = "3.0.0"


class ErrorResponse(BaseModel):
    detail: str
