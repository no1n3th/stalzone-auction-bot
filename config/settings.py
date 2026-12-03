"""Central application settings (pydantic-settings, env-driven)."""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Literal
from urllib.parse import quote

from pydantic import SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULT_BASE_API_URL = "https://eapi.stalzone.com"
DEMO_BASE_API_URL = "https://dapi.stalzone.com"
EXBO_TOKEN_URL = "https://exbo.net/oauth/token"


class ConfigurationError(RuntimeError):
    """Raised when the runtime configuration is unusable (fail fast at startup)."""


#: Canonical rarity names (quality 0..5). ``utils.notify_card.RARITY_MAP`` is
#: the single source of truth for names *and* colours; this mapping mirrors it.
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
    # "secret": Secret Based Auth (Client-Id / Client-Secret headers, no token).
    # "token": legacy OAuth2 client_credentials grant against exbo_url (scope="").
    auth_method: Literal["secret", "token"] = "secret"
    exbo_url: str = EXBO_TOKEN_URL  # only used when auth_method == "token"
    api_compatibility: Literal["stalzone", "stalcraft"] = "stalzone"
    auction_lots_path_tpl: str = "/auction/{item}/lots"
    auction_history_path_tpl: str = "/auction/{item}/history"
    api_timeout_sec: float = 15.0
    api_max_retries: int = 3
    scan_max_pages: int = 3
    scan_limit: int = 200  # API hard cap

    # --- Rate limiting ---
    rate_limit_capacity: int = 400
    rate_limit_window_sec: int = 60

    # --- Scanner ---
    liquid_interval_sec: int = 60
    illiquid_interval_multiplier: float = 6.0
    illiquid_default_weight: float = 6.67  # x6.67 when no explicit threshold
    scan_batch_size: int = 8
    fee_pct: float = 5.0  # auction fee, %
    liquid_earnings_by_quality_json: str = '{"0": 10, "1": 12, "2": 16, "3": 14, "4": 18, "5": 23}'
    # Decoupled from ring-buffer capacity so deduplicated tiers reach statistical significance.
    min_sample_size: int = 10
    # mid-upgrade multipliers
    mid_low_multiplier: float = 1.01  # +2..+9  vs P_ref(0)
    mid_high_multiplier: float = 0.80  # +10..+11 vs P_ref(15)
    mid_top_multiplier: float = 0.90  # +12..+14 vs P_ref(15)

    # --- History / ring buffer ---
    history_rows_per_item: int = 500
    history_cheapest_only: bool = False
    history_retention_days: int = 90
    history_sync_interval_sec: float = 900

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

    # --- Seasonality ---
    season_notifications_enabled: bool = False
    season_prewarn_days: int = 7
    seasonal_history_window_days: int = 14
    season_dip_buy_pct: float = 30.0
    season_check_interval_sec: float = 3600

    # --- Notifications ---
    discord_webhook_url: SecretStr = SecretStr("")
    discord_extra_webhooks_json: str = "[]"
    #: card display timezone (footer times): MSK by default so live cards
    #: show 16:06 instead of the raw UTC 13:06
    timezone: str = "Europe/Moscow"
    notify_cooldown_min: int = 30
    notify_batch_size: int = 10
    notify_send_interval_sec: float = 2.0
    notify_queue_size: int = 1000
    chart_enabled: bool = True
    # Trade-off: 2.0s across ~62 liquid items (~1860 req/min) exhausts the 400 req/min
    # API budget and flattens tier weights; 5.0s keeps adaptive polling within budget.
    hot_poll_interval_sec: float = 5.0  # adaptive polling: items with active lots
    cold_poll_interval_sec: float = 30.0  # adaptive polling: zero-lot items
    items_sync_interval_sec: int = 300  # stalzone-database new-item check period
    auto_track_new_items: bool = True  # hot-reload new items into the scanner

    # --- Telegram bot (second notification channel) ---
    telegram_bot_token: SecretStr = SecretStr("")
    telegram_chat_ids: str = ""  # comma-separated chat ids (subscribers)
    telegram_subscribe_secret: SecretStr = SecretStr("")  # /subscribe <secret> phrase
    telegram_rate_per_sec: float = 30.0  # global Telegram throttle (~30 msg/sec)

    # --- Notification routing (split routing: notify via proxy, API direct) ---
    # Stalzone API traffic is always direct (low ping from the host region);
    # only Discord/Telegram notifications may go through a proxy.
    notify_proxy_url: str = ""  # e.g. socks5://user:pass@host:1080 or http://host:8080
    discord_proxy_url: str = ""  # per-channel override; falls back to notify_proxy_url
    telegram_proxy_url: str = ""  # per-channel override; falls back to notify_proxy_url
    telegram_api_base_url: str = ""  # optional reverse-proxy of https://api.telegram.org
    # Comma-separated pools of proxy strategies (e.g. local byedpi/ciadpi SOCKS5
    # instances on ports 1081..1085). The pool wins over the single *_proxy_url.
    notify_proxy_urls: str = ""
    discord_proxy_urls: str = ""
    telegram_proxy_urls: str = ""

    # --- Database ---
    database_url: str = "sqlite+aiosqlite:///./data/stalzone.db"

    # --- System / ops ---
    log_level: str = "INFO"
    log_json: bool = True
    oom_watchdog_mb: int = 50
    oom_check_interval_sec: float = 30
    metrics_enabled: bool = True
    items_db_refresh_hours: int = 24
    items_db_path: str = "data/items_db.json"
    items_db_sha_cache_path: str = "data/items_db_sha.json"
    artifacts_config_path: str = "config/artifacts.yaml"
    seasons_config_path: str = "config/seasons.yaml"
    config_reload_interval_sec: float = 30

    @field_validator("region")
    @classmethod
    def _region_upper(cls, v: str) -> str:
        v = v.upper()
        if v not in {"RU", "EU", "NA", "SEA"}:
            raise ValueError(f"unsupported region: {v}")
        return v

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
        try:
            extra = json.loads(self.discord_extra_webhooks_json)
            hooks.extend(str(h) for h in extra if h)
        except json.JSONDecodeError:
            pass
        return hooks

    @property
    def telegram_chat_id_list(self) -> list[int]:
        """Static chat ids from the env (merged with DB subscribers at runtime)."""
        out: list[int] = []
        for part in self.telegram_chat_ids.split(","):
            part = part.strip()
            if part:
                try:
                    out.append(int(part))
                except ValueError:
                    continue
        return out

    # --- effective proxy per notification channel (split routing) ---
    @staticmethod
    def _split_csv(raw: str) -> list[str]:
        return [p.strip() for p in raw.split(",") if p.strip()]

    def get_discord_proxies(self) -> list[str]:
        """Ordered proxy-strategy pool for Discord traffic.

        Priority: discord_proxy_urls -> notify_proxy_urls ->
        discord_proxy_url -> notify_proxy_url.
        """
        return (
            self._split_csv(self.discord_proxy_urls)
            or self._split_csv(self.notify_proxy_urls)
            or self._split_csv(self.discord_proxy_url)
            or self._split_csv(self.notify_proxy_url)
        )

    def get_telegram_proxies(self) -> list[str]:
        """Ordered proxy-strategy pool for Telegram traffic.

        Priority: telegram_proxy_urls -> notify_proxy_urls ->
        telegram_proxy_url -> notify_proxy_url.
        """
        return (
            self._split_csv(self.telegram_proxy_urls)
            or self._split_csv(self.notify_proxy_urls)
            or self._split_csv(self.telegram_proxy_url)
            or self._split_csv(self.notify_proxy_url)
        )

    @property
    def discord_effective_proxy(self) -> str:
        """First (sticky) proxy URL for Discord traffic."""
        proxies = self.get_discord_proxies()
        return proxies[0] if proxies else ""

    @property
    def telegram_effective_proxy(self) -> str:
        """First (sticky) proxy URL for Telegram traffic."""
        proxies = self.get_telegram_proxies()
        return proxies[0] if proxies else ""

    @property
    def is_demo_mode(self) -> bool:
        """Public demo API access does not require registered app credentials."""
        return self.base_api_url.rstrip("/").lower() == DEMO_BASE_API_URL.lower()

    def validate_api_credentials(self) -> None:
        """Fail fast when the API app credentials are missing.

        Without a registered application (Client-Id / Client-Secret issued by
        the Stalzone API Management Telegram bot via /newapp) the scanner
        cannot fetch any auction data, so starting is pointless. The public
        demo endpoint (``dapi.stalzone.com``) is exempt from this check.
        """
        if self.is_demo_mode:
            return
        if not self.client_id or not self.client_secret.get_secret_value():
            raise ConfigurationError(
                "CLIENT_ID / CLIENT_SECRET are not set: register an application "
                "with the Stalzone API Management Telegram bot (/newapp, EXBO account), "
                "put Client-Id and Client-Secret into .env. "
                f"For a smoke test without registration use the demo API: "
                f"BASE_API_URL={DEMO_BASE_API_URL} with public demo tokens."
            )

    def resolve_path(self, p: str) -> Path:
        path = Path(p)
        return path if path.is_absolute() else BASE_DIR / path

    # --- auction endpoint paths (region-prefixed, item ids are case-sensitive) ---
    def auction_lots_path(self, item_id: str) -> str:
        """Relative API path for the active lots of an item."""
        return f"/{self.region}" + self.auction_lots_path_tpl.format(item=quote(item_id, safe=""))

    def auction_history_path(self, item_id: str) -> str:
        """Relative API path for the sales history of an item."""
        return f"/{self.region}" + self.auction_history_path_tpl.format(
            item=quote(item_id, safe="")
        )


@lru_cache
def get_settings() -> Settings:
    return Settings()
