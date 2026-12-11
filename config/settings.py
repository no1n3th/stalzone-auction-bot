"""Central application settings (pydantic-settings, env-driven)."""

from __future__ import annotations

import contextlib
import json
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote

from pydantic import SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from scanner.pricing import LIQUID_EARNINGS_BY_QUALITY_PCT

PROD_BASE_API_URL = "https://eapi.stalcraft.net"
DEMO_BASE_API_URL = "https://dapi.stalcraft.net"
DEFAULT_BASE_API_URL = PROD_BASE_API_URL
EXBO_TOKEN_URL = "https://exbo.net"


class ConfigurationError(RuntimeError):
    """Raised when the runtime configuration is unusable (fail fast at startup)."""


QUALITY_NAMES: dict[int, str] = {
    0: "Обычный",
    1: "Необычный",
    2: "Особый",
    3: "Редкий",
    4: "Исключительный",
    5: "Легендарный",
}

BASE_DIR = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    """All knobs are env-configurable; defaults are production-safe."""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # --- Stalzone API ---
    base_api_url: str = DEFAULT_BASE_API_URL
    demo_base_api_url: str = DEMO_BASE_API_URL
    region: str = "RU"  # RU | EU | NA | SEA
    client_id: str = ""
    client_secret: SecretStr = SecretStr("")
    auth_method: Literal["secret", "token"] = "secret"
    exbo_url: str = EXBO_TOKEN_URL
    api_demo_mode: bool = False
    api_compatibility: Literal["stalzone", "stalcraft"] = "stalzone"
    auction_lots_path_tpl: str = "/auction/{item}/lots"
    auction_history_path_tpl: str = "/auction/{item}/history"
    api_timeout_sec: float = 15.0
    api_max_retries: int = 3
    scan_limit: int = 200  # API hard cap

    # --- Rate limiting ---
    rate_limit_capacity: int = 400
    rate_limit_window_sec: int = 60
    scan_budget_reserve: float = 20.0
    history_budget_reserve: float = 60.0
    history_starvation_max_minutes: int = 15

    # --- Scanner ---
    liquid_interval_sec: int = 60
    illiquid_interval_multiplier: float = 6.0
    illiquid_default_weight: float = 6.67
    scan_batch_size: int = 8
    fee_pct: float = 5.0
    min_profit_rub: float = 5000.0
    liquid_earnings_by_quality_json: str = json.dumps(
        {str(k): int(v) for k, v in LIQUID_EARNINGS_BY_QUALITY_PCT.items()}
    )
    min_sample_size: int = 10
    mid_low_multiplier: float = 1.01
    mid_high_multiplier: float = 0.80
    mid_top_multiplier: float = 0.90
    global_min_quality: int = 2
    global_max_quality: int = 5
    allowed_tiers: str = "S,A,B,C,D"
    upgrade_scan_mode: Literal["tier_plus_one", "all", "base_only"] = "tier_plus_one"
    mid_upgrade_quality_step: int = 1
    s_tier_mid_upgrade_min_quality: int = 3
    min_lot_points: int = 1
    min_lot_price_rub: float = 100_000.0
    lot_duration_tolerance_hours: float = 0.1
    lot_allowed_durations_hours: str = "6,12,24,48"
    fresh_48h_enabled: bool = True
    fresh_48h_tiers: str = "S"
    fresh_48h_max_age_sec: int = 300
    fresh_48h_interval_sec: float = 3.0
    fresh_48h_budget_rps: float = 1.2
    points_rarity_weights_json: str = '{"2": 2, "3": 5, "4": 3, "5": 1}'
    season_active_bonus_points: int = 6
    season_growth_bonus_points: int = 2
    season_decline_bonus_points: int = -1

    # --- History / ring buffer ---
    history_rows_per_item: int = 500
    history_cheapest_only: bool = False
    history_retention_days: int = 90
    history_sync_interval_sec: float = 900
    monotonic_min_samples: int = 0
    analytics_use_robust_windows: bool = False

    # --- Meta analytics ---
    meta_monitor_enabled: bool = False
    dump_drop_pct: float = 20.0
    dump_window_hours: int = 24
    meta_exit_min_lots: int = 10
    meta_exit_below_avg_pct: float = 25.0
    stabilization_hours: int = 48
    stabilization_max_spread_pct: float = 15.0
    meta_enter_window_hours: int = 6
    meta_enter_surge_pct: float = 50.0
    fast_adapt_weight: float = 3.0
    meta_check_interval_sec: float = 600
    meta_notify_cooldown_min: int = 180

    # --- Seasonality ---
    season_notifications_enabled: bool = False
    season_prewarn_days: int = 7
    seasonal_history_window_days: int = 14
    season_dip_buy_pct: float = 30.0
    season_check_interval_sec: float = 3600
    nerf_crash_drop_pct: float = 35.0

    # --- Notifications & DLQ ---
    discord_webhook_url: SecretStr = SecretStr("")
    discord_extra_webhooks_json: str = "[]"
    timezone: str = "Europe/Moscow"
    notify_cooldown_min: int = 30
    notify_batch_size: int = 10
    notify_send_interval_sec: float = 2.0
    notify_queue_size: int = 1000
    chart_enabled: bool = True
    hot_poll_interval_sec: float = 5.0
    cold_poll_interval_sec: float = 30.0
    items_sync_interval_sec: int = 300
    auto_track_new_items: bool = False
    dlq_lease_sec: int = 300
    dlq_dead_retention_days: int = 14
    notifications_retention_days: int = 30

    # --- Telegram bot ---
    telegram_bot_token: SecretStr = SecretStr("")
    telegram_chat_ids: str = ""
    telegram_subscribe_secret: SecretStr = SecretStr("")
    telegram_rate_per_sec: float = 30.0

    # --- Notification routing (split routing) ---
    notify_proxy_url: str = ""
    discord_proxy_url: str = ""
    telegram_proxy_url: str = ""
    telegram_api_base_url: str = ""
    notify_proxy_urls: str = ""
    discord_proxy_urls: str = ""
    telegram_proxy_urls: str = ""

    # --- Database ---
    database_url: str = "sqlite+aiosqlite:///./data/stalzone.db"
    run_migrations_on_start: bool = True
    db_busy_timeout_ms: int = 30000
    db_wal_autocheckpoint_pages: int = 1000
    db_pool_size: int = 10
    db_max_overflow: int = 5
    db_pool_timeout_sec: int = 30
    db_pool_recycle_sec: int = 1800
    db_statement_timeout_ms: int = 30000

    # --- System / ops ---
    log_level: str = "INFO"
    log_json: bool = True
    oom_watchdog_mb: int = 50
    oom_check_interval_sec: float = 30
    metrics_enabled: bool = True
    metrics_http_enabled: bool = True
    metrics_http_host: str = "127.0.0.1"
    metrics_http_port: int = 9100
    items_db_refresh_hours: int = 24
    items_db_path: str = "data/items_db.json"
    dynamic_artifacts_path: str = "data/dynamic_artifacts.json"
    items_db_sha_cache_path: str = "data/items_db_sha.json"
    artifacts_config_path: str = "config/artifacts.yaml"
    seasons_config_path: str = "config/seasons.yaml"
    config_reload_interval_sec: float = 30
    shutdown_grace_sec: float = 45.0

    @field_validator("region")
    @classmethod
    def _region_upper(cls, v: str) -> str:
        v = v.upper()
        if v not in {"RU", "EU", "NA", "SEA"}:
            raise ValueError(f"unsupported region: {v}")
        return v

    @model_validator(mode="before")
    @classmethod
    def _default_monotonic_min_samples(cls, data: Any) -> Any:
        if isinstance(data, dict):
            has_mono = any(k.lower() == "monotonic_min_samples" for k in data)
            if not has_mono:
                raw_min = next(
                    (v for k, v in data.items() if k.lower() == "min_sample_size"),
                    10,
                )
                with contextlib.suppress(TypeError, ValueError):
                    data = {**data, "monotonic_min_samples": int(raw_min)}
        return data

    @model_validator(mode="after")
    def _validate_sample_vs_ring_cap(self) -> Settings:
        if self.min_sample_size > self.history_rows_per_item:
            raise ValueError(
                f"min_sample_size ({self.min_sample_size}) cannot exceed "
                f"history_rows_per_item ({self.history_rows_per_item})"
            )
        try:
            raw_eq = json.loads(self.liquid_earnings_by_quality_json)
            if not isinstance(raw_eq, dict):
                raise ValueError("liquid_earnings_by_quality_json must be a JSON object")
            for k, v in raw_eq.items():
                int(k)
                float(v)
        except Exception as exc:
            raise ValueError(f"invalid liquid_earnings_by_quality_json: {exc}") from exc
        try:
            raw_wh = json.loads(self.discord_extra_webhooks_json)
            if not isinstance(raw_wh, list):
                raise ValueError("discord_extra_webhooks_json must be a JSON list")
        except Exception as exc:
            raise ValueError(f"invalid discord_extra_webhooks_json: {exc}") from exc
        if not (0 <= self.global_min_quality <= 5 and 0 <= self.global_max_quality <= 5):
            raise ValueError("global_min_quality and global_max_quality must be 0..5")
        if self.global_min_quality > self.global_max_quality:
            raise ValueError("global_min_quality cannot exceed global_max_quality")
        if not (1 <= self.min_lot_points <= 20):
            raise ValueError("min_lot_points must be 1..20")
        try:
            raw_pw = json.loads(self.points_rarity_weights_json)
            if not isinstance(raw_pw, dict):
                raise ValueError("points_rarity_weights_json must be a JSON object")
            for k, v in raw_pw.items():
                int(k)
                float(v)
        except Exception as exc:
            raise ValueError(f"invalid points_rarity_weights_json: {exc}") from exc
        return self

    @property
    def allowed_tier_set(self) -> set[str]:
        return {p.strip().upper() for p in self.allowed_tiers.split(",") if p.strip()}

    @property
    def allowed_duration_hours_tuple(self) -> tuple[float, ...]:
        out: list[float] = []
        for part in self.lot_allowed_durations_hours.split(","):
            part = part.strip()
            if part:
                try:
                    out.append(float(part))
                except ValueError:
                    continue
        return tuple(out) or (6.0, 12.0, 24.0, 48.0)

    @property
    def fresh_48h_tier_set(self) -> set[str]:
        return {p.strip().upper() for p in self.fresh_48h_tiers.split(",") if p.strip()}

    @property
    def points_rarity_weights(self) -> dict[int, float]:
        raw = json.loads(self.points_rarity_weights_json)
        return {int(k): float(v) for k, v in raw.items()}

    @property
    def fee(self) -> float:
        return self.fee_pct / 100.0

    @property
    def liquid_earnings_by_quality(self) -> dict[int, float]:
        raw = json.loads(self.liquid_earnings_by_quality_json)
        return {int(k): float(v) for k, v in raw.items()}

    @property
    def discord_webhooks(self) -> list[str]:
        hooks: list[str] = []
        primary = self.discord_webhook_url.get_secret_value()
        if primary:
            hooks.append(primary)
        extra = json.loads(self.discord_extra_webhooks_json)
        hooks.extend(str(h) for h in extra if h)
        return hooks

    @property
    def telegram_chat_id_list(self) -> list[int]:
        out: list[int] = []
        for part in self.telegram_chat_ids.split(","):
            part = part.strip()
            if part:
                try:
                    out.append(int(part))
                except ValueError:
                    continue
        return out

    @staticmethod
    def _split_csv(raw: str) -> list[str]:
        return [p.strip() for p in raw.split(",") if p.strip()]

    def get_discord_proxies(self) -> list[str]:
        return (
            self._split_csv(self.discord_proxy_urls)
            or self._split_csv(self.notify_proxy_urls)
            or self._split_csv(self.discord_proxy_url)
            or self._split_csv(self.notify_proxy_url)
        )

    def get_telegram_proxies(self) -> list[str]:
        return (
            self._split_csv(self.telegram_proxy_urls)
            or self._split_csv(self.notify_proxy_urls)
            or self._split_csv(self.telegram_proxy_url)
            or self._split_csv(self.notify_proxy_url)
        )

    @property
    def discord_effective_proxy(self) -> str:
        proxies = self.get_discord_proxies()
        return proxies[0] if proxies else ""

    @property
    def telegram_effective_proxy(self) -> str:
        proxies = self.get_telegram_proxies()
        return proxies[0] if proxies else ""

    @property
    def is_demo_mode(self) -> bool:
        return bool(self.api_demo_mode)

    def validate_api_credentials(self) -> None:
        if self.is_demo_mode:
            return
        if not self.client_id or not self.client_secret.get_secret_value():
            raise ConfigurationError(
                "CLIENT_ID / CLIENT_SECRET are not set: register an application "
                "with the Stalzone API Management Telegram bot (/newapp, EXBO account), "
                "put Client-Id and Client-Secret into .env. "
                "For a smoke test without registration set API_DEMO_MODE=true in .env."
            )

    def resolve_path(self, p: str) -> Path:
        path = Path(p)
        return path if path.is_absolute() else BASE_DIR / path

    def auction_lots_path(self, item_id: str) -> str:
        return f"/{self.region}" + self.auction_lots_path_tpl.format(item=quote(item_id, safe=""))

    def auction_history_path(self, item_id: str) -> str:
        return f"/{self.region}" + self.auction_history_path_tpl.format(
            item=quote(item_id, safe="")
        )

    @property
    def api_group(self) -> dict[str, object]:
        return {
            "base_api_url": self.base_api_url,
            "region": self.region,
            "auth_method": self.auth_method,
            "api_demo_mode": self.api_demo_mode,
        }

    @property
    def scanner_group(self) -> dict[str, object]:
        return {
            "liquid_interval_sec": self.liquid_interval_sec,
            "scan_batch_size": self.scan_batch_size,
            "min_sample_size": self.min_sample_size,
        }

    @property
    def notifications_group(self) -> dict[str, object]:
        return {
            "notify_cooldown_min": self.notify_cooldown_min,
            "notify_batch_size": self.notify_batch_size,
            "chart_enabled": self.chart_enabled,
        }

    @property
    def db_group(self) -> dict[str, object]:
        return {
            "database_url": self.database_url,
            "db_pool_size": self.db_pool_size,
            "db_busy_timeout_ms": self.db_busy_timeout_ms,
        }


@lru_cache
def get_settings() -> Settings:
    return Settings()
