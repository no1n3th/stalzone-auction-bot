# Changelog

## ? 2026-12-05 (Audit Round 5 ? `F-26`..`F-50`)
- **Correctness (`P1`)**: Validated `Lot.quality` in `0..5` (`F-26`, `F-27`); cleared stale `market_lots` and guarded `HistoryMetaProvider.cheap_lots_count` by snapshot age on API failures (`F-33`, `F-45`).
- **Reliability & Observability**: Added `stalzone_dpi_bypass_switches` Prometheus counter (`F-39`), explicit `sys.exit(75)` on OOM watchdog trigger (`F-37`), warning log when `sync_items_db` finishes with zero updates (`F-34`), and exponential backoff (`2s..60s`) on Telegram polling reconnects (`F-46`).
- **Persistence & Security**: Persisted `/subscribe` failed attempts in SQLite/PostgreSQL (`015_subscribe_rate_limit.py`) across restarts (`F-30`) and capped adaptive `TokenBucket.refill_rate` at `2x` base (`F-50`).
- **Architecture & Hygiene**: Deduplicated default earnings table (`F-28`), removed unused `price` parameter (`F-29`), removed dead `engine_context` and `daily_avg` fallbacks (`F-31`, `F-41`), parsed ISO timestamps with timezone offsets first in `utils/chart.py` (`F-35`), moved `monotonic_min_samples` default into `before` validator (`F-36`), added `mem_limit: 256m` to `backup` service (`F-40`), and split multi-regression test (`F-32`). See [reports/03_round5_report.md](reports/03_round5_report.md).

## ? 2026-12-04 (Audit Round 4 ? `F-01`..`F-25`)
- Production EXBO API default (`eapi.stalcraft.net`) with explicit `API_DEMO_MODE`, `/metrics` + `/healthz` HTTP server, bounded graceful shutdown (`stop_grace_period: 60s`), atomic `dynamic_artifacts.json`, dual-layer secret masking, and `014_notifications_created_at`. See [reports/02_round4_report.md](reports/02_round4_report.md).

## ? 2026-12-03 (Rounds 1?3 ? `WS-0`..`WS-11`, `G1`..`G8`)
- Weighted liquidity-tier scanner (`S..D`), outlier-resistant `_robust_avg` with 31 golden cases, 14 idempotent Alembic migrations (`001`..`013_drop_guard`), DLQ lease/skip-locked workers, and `byedpi` proxy rotation. See [reports/00_master_report.md](reports/00_master_report.md) and [reports/01_round2_report.md](reports/01_round2_report.md).
