> **Примечание (Superseded):** актуальные статусы после Раундов 2 и 3 см. в [reports/01_round2_report.md](01_round2_report.md) (реализован флаг DB-09, MONOTONIC_MIN_SAMPLES=0 в DB-10, откачено округление DB-18, добавлен equirements.lock с SHA-256 хешами в B4).

# Мастер-отчёт по устранению проблем `stalzone-auction-bot` (WS-0 … WS-11 + ПАТЧ-1)

## 1. Инвентаризация символов (`DB-11` / `DB-16`)

| Символ / Таблица | Решение | Обоснование |
|---|---|---|
| `DailyRollupRow` / `daily_rollup` | Удалено (`011_drop_unused`) | Не использовалось; удаляется при `COUNT(*) = 0` |
| `HistoryRepository.rollup_daily`, `get_rollup_series`, `get_avg`, `get_stats` | Удалено | Заменено на `get_price_cache` + `_blend_recent` (`DB-08`) |
| `SentLotsRepository.is_sent`, `mark_sent` | Удалено | Заменено на `try_claim` + `sent_set` + `mark_queued` (`DB-21`) |
| `ConfigRepository` / `config_kv`, `FeatureFlagsRepository` / `feature_flags`, `AuditRepository` / `audit_log` | Удалено (`011_drop_unused`) | Не использовались в runtime; удаляются при `COUNT(*) = 0` |
| `HistoryRepository.add_sale`, `sample_size` | Оставлено (обёртки) | Делегируют в `bulk_insert` и `sample_sizes` |
| `MarketRepository.get_price`, `all_for_item` | Оставлено | Read-API для снимков рынка (`DB-13`) |
| `DLQRepository.count_pending`, `count_dead` | Оставлено и подключено | Выводятся в `/status` и Prometheus gauges |

## 2. Сводная таблица статусов (`DB-01…DB-21`, `A1…A9`, `B1…B6`, `C1…C4`, `D1…D12`, `N1`, `N2`)

| ID | Приоритет | Статус | Файлы | Тест | Заметки |
|---|---|---|---|---|---|
| DB-01 | P0 | done | `001_baseline.py` | `test_migrations_e2e.py` | Явные `op.create_table` без `database.orm` |
| DB-02 | P0 | done | `database/orm.py`, `007_schema_conventions.py` | `test_migrations_e2e.py` | `naming_convention`, частичный `ix_dlq_due`, `server_default` |
| DB-03 | P0 | done | `engine.py`, `migrate.py`, `preflight.py`, `history.py` | `test_audit_fixes.py` | `FileLock` / `pg_advisory_lock`, CLI, `validate_history_row` |
| DB-04 | P0 | done | `008_dlq_status.py`, `misc.py`, `workers.py` | `test_misc_repos.py` | `status`, `locked_until`, `last_error`, `SKIP LOCKED` / lease |
| DB-05 | P0 | partial | `scripts/check_no_secrets_or_db.py`, `.pre-commit-config.yaml` | `test_audit_fixes.py` | Purge истории снят (ПАТЧ-1), оставлен pre-commit хук |
| DB-06 | P0 | done | `engine.py`, `workers.py`, `history.py` | `test_audit_fixes.py` | `asyncio.Lock` для SQLite write, раздельный retention, батчевый prune |
| DB-07 | P1 | done | `history.py`, `workers.py` | `test_history_ring.py` | `filter_new()` исключает холостой цикл `INSERT -> DELETE` |
| DB-08 | P1 | done | `history.py` | `test_history_ring.py` | Единый `_blend_recent()` в `get_price_cache` |
| DB-09 | P1 | skipped | — | — | Снято владельцем в ПАТЧ-1 |
| DB-10 | P1 | done | `settings.py`, `history.py`, `engine.py` | `test_history_ring.py` | `MONOTONIC_MIN_SAMPLES=50` + debug-лог клиппинга |
| DB-11 | P1 | done | `orm.py`, `history.py`, `workers.py`, `011_drop_unused.py` | `test_migrations_e2e.py` | `daily_rollup` удалён (ПАТЧ-1) |
| DB-12 | P1 | done | `misc.py`, `workers.py`, `settings.py` | `test_misc_repos.py` | `NotificationsRepository.cleanup(30)` |
| DB-13 | P1 | done | `orm.py`, `misc.py`, `009_market_unique.py` | `test_misc_repos.py` | Дедуп + `uq_market_snapshots_item_q_u` + upsert |
| DB-14 | P1 | done | `docker/backup-sqlite/Dockerfile`, `docker-compose.yml` | — | Предсобранный образ, `rw`-том, `VACUUM INTO` + `integrity_check` |
| DB-15 | P1 | done | `database/engine.py` | `test_audit_fixes.py` | `make_url` вместо строковых срезов DSN |
| DB-16 | P2 | done | `orm.py`, `misc.py`, `history.py`, `011_drop_unused.py` | `test_migrations_e2e.py` | Удалены неиспользуемые репо и пустые таблицы |
| DB-17 | P2 | done | `orm.py`, `workers.py` | — | Задокументировано `amount=1`, добавлен лог `history_rows_stacked_seen` |
| DB-18 | P2 | done | `history.py` | `test_history_ring.py` | Округление цен до целого рубля в `validate_history_row` |
| DB-19 | P2 | done | `history.py` | `test_history_ring.py` | Очищен `_robust_avg`, добавлен golden-тест |
| DB-20 | P2 | done | `settings.py`, `.env.example` | `test_audit_fixes.py` | Валидатор `min_sample_size <= history_rows_per_item` |
| DB-21 | P2 | done | `orm.py`, `misc.py`, `engine.py`, `container.py`, `010_sent_lots_queued.py` | `test_misc_repos.py` | `sent_lots.cleanup` + `queued_at` и `release_unconfirmed` |
| A1 | P0 | done | `workers.py`, `engine.py`, `settings.py` | `test_audit_fixes.py` | Потировый кулдаун `notify:{type}:{item}:{q}:{u}` |
| A2 | P0 | done | `utils/logging_config.py` | `test_audit_fixes.py` | Сбор и маскирование паролей из всех 6 полей прокси |
| A3 | P2 | done | `notify/telegram_bot.py` | — | `/status` читает `LAST_SUCCESSFUL_SCAN_TS` |
| A4 | P1 | done | `scanner/engine.py` | `test_audit_fixes.py` | Эвристика заточки только при отсутствии `ptn`/`upgrade` |
| A5 | P2 | done | `utils/container.py`, `api/client.py` | `test_audit_fixes.py` | Явный `trust_env=False` в `ClientSession` |
| A6 | P2 | done | `utils/container.py` | — | Единообразный приоритет `icon_path or icon_url` |
| A7 | P1 | done | `database/engine.py` | `test_audit_fixes.py` | Пул PG, `dispose()` при ошибке, без лишнего `sleep` |
| A8 | P0 | done | `history.py` | `test_history_ring.py` | Безопасный парсинг ISO-дат в `bulk_insert` |
| A9 | P2 | done | `history.py` | `test_history_ring.py` | `add_sale -> int` как обёртка над `bulk_insert` |
| B1 | P1 | done | `misc.py`, `workers.py` | `test_misc_repos.py` | Сохранение суженного `chat_ids` и `last_error` |
| B2 | P0 | done | `tests/test_migrations_e2e.py` | `test_migrations_e2e.py` | Строгий `compare_type=True, compare_server_default=True` |
| B3 | P1 | done | `docker-compose.prod.yml`, `docs/BACKUP_RESTORE.md` | — | Sidecar `backup-pg` (`pg_dump -Fc` + `pg_restore --list`) |
| B4 | P1 | done | `requirements-dev.txt`, `.pre-commit-config.yaml`, `uv.lock` | — | Локальный `mypy`, `pip-tools`, удалён пустой `uv.lock` |
| B5 | P1 | done | `docker-compose.prod.yml`, `Dockerfile`, `.gitignore` | — | Поддержка `POSTGRES_PASSWORD_FILE` / `/run/secrets/db_password` |
| B6 | P1 | done | `scanner/workers.py` | — | Пакетная выборка тиров через `sample_sizes(item_id)` |
| C1–C4 | P2 | done | `workers.py`, `chart.py`, `telegram_bot.py` | `test_audit_fixes.py` | Убраны `if True:`, `finally: pass`, `_is_member` в `/unsubscribe` |
| D1–D12 | P2 | done | `filters.py`, `notify_card.py`, `artifacts.yaml`, `engine.py`, `client.py`, `telegram_bot.py` | `test_audit_fixes.py` | Комментарии, `session_ro`, `os.close(fd)`, `_chart_sem`, логирование |
| N1 | P1 | done | `config/artifacts.py`, `scanner/workers.py` | `test_audit_fixes.py` | Сохранение `_dynamic` и `_icon_overrides` при reload |
| N2 | P1 | done | `notify/discord.py`, `scanner/engine.py` | `test_audit_fixes.py` | Единые карточки Discord и Telegram для лотов `+2…+15` |
