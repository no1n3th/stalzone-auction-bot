# Round 5 Completion Report (F-26 .. F-50 ? 10/10 Hardening)

All findings from the 2026-12-05 audit (`1d9171f`) have been addressed and verified on branch `feat/round-5-10of10`:

| ID | Priority | Status | Summary |
|---|---|---|---|
| `F-26`, `F-27` | P1 | CLOSED | Added `@field_validator("quality")` (`0..5`) on `Lot` (`models/lot.py`). |
| `F-33`, `F-45` | P1 | CLOSED | Cleared stale `market_lots` on API failure (`scanner/engine.py`) and added snapshot age guard in `HistoryMetaProvider.cheap_lots_count` (`scanner/providers.py`, `scanner/workers.py`). |
| `F-39` | P2 | CLOSED | Added `stalzone_dpi_bypass_switches` Prometheus counter in `ProxyRotator.rotate` (`notify/proxy_pool.py`). |
| `F-37` | P2 | CLOSED | Updated `oom_monitor_worker` (`scanner/workers.py`) to call `sys.exit(75)` after 3 low-headroom samples. |
| `F-34` | P2 | CLOSED | Logged `items_db_sync_zero_updated_fallback_local` warning in `StalzoneClient.sync_items_db` (`api/client.py`). |
| `F-28` | P2 | CLOSED | Unified default `liquid_earnings_by_quality_json` in `config/settings.py` with `LIQUID_EARNINGS_BY_QUALITY_PCT`. |
| `F-29` | P2 | CLOSED | Removed unused `price` parameter from `ArtifactRegistry.threshold_for` and `ScanContext.tier_threshold_for`. |
| `F-31` | P2 | CLOSED | Removed dead `ctx.engine_context` fallback from `ProfitFilter` (`scanner/filters.py`). |
| `F-41` | P2 | CLOSED | Removed dead `except AttributeError` fallback in `AuctionScanner._render_chart` (`scanner/engine.py`). |
| `F-30` | P2 | CLOSED | Persisted failed `/subscribe` attempts in `subscribe_attempts` (`015_subscribe_rate_limit.py`, `SubscribeRateLimitRepository`) across restarts. |
| `F-32` | P2 | CLOSED | Split multi-regression test in `tests/test_round2.py` into focused tests. |
| `F-35` | P2 | CLOSED | Prioritized `datetime.fromisoformat` in `utils/chart.py:_as_ts` to preserve timezone offsets. |
| `F-36` | P2 | CLOSED | Moved default `monotonic_min_samples` initialization into `@model_validator(mode="before")` in `config/settings.py`. |
| `F-40` | P2 | CLOSED | Added `mem_limit: 256m` to `backup` service in `docker-compose.yml` and created `CHANGELOG.md`. |
| `F-46` | P2 | CLOSED | Added exponential backoff (`2s -> 60s`) on network errors in `TelegramBot._poll_until_stopped`. |
| `F-48` | P2 | NO-OP | Confirmed `math.isfinite(price)` in `validate_history_row` already rejects `inf`/`nan`. |
| `F-50` | P2 | CLOSED | Hard-capped `TokenBucket.refill_rate <= base_refill_rate * 2.0` in `utils/rate_limiter.py`. |
