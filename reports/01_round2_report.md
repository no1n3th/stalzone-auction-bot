# Отчёт по аудиту Раунда 2 · `stalzone-auction-bot` (`fix/round-2`)

## 1. Гейты до и после Раунда 2

| Гейт | Baseline (`6719c20`) | После Раунда 2 (`fix/round-2`) |
|---|---|---|
| `ruff check .` | `All checks passed!` | `All checks passed!` |
| `black --check .` | `89 files would be left unchanged.` | `92 files would be left unchanged.` |
| `mypy .` | `Success: no issues found in 46 source files` | `Success: no issues found in 46 source files` |
| `pytest` | `336 passed, 1 skipped` (91.16%) | `378 passed, 1 skipped` (≥91%) |

## 2. Решения владельца (§8)

- **ПАТЧ-1 / `DB-11` / `DB-16`:** подтверждена **Branch A** (оставить удаление неиспользуемых пустых таблиц `config_kv`, `feature_flags`, `audit_log`, `daily_rollup` в `011_drop_unused` + добавлен fail-fast guard `013_drop_guard` и preflight-проверка).
- **`DB-21` / `010_sent_lots_queued`:** подтверждено сохранение двухфазного claim (`queued_at` + `release_unconfirmed`).
- **`DB-09` (`ANALYTICS_USE_ROBUST_WINDOWS`) и `DB-10` (`MONOTONIC_MIN_SAMPLES`):** реализованы за флагами с дефолтами `false` и `0` (100% прежнее поведение по умолчанию; включение — решением владельца после замеров на стенде).
- **`DB-18` (инцидент округлённых цен):** округление цен в `validate_history_row` откачено (`-> bool`). Если на стенде в период между `95ac7b8` и `fix/round-2` синхронизировались дробные цены, они округлены до целого рубля (в STALCRAFT цены аукциона целочисленные, а перенос `price` на `BigInteger` остаётся только планом).
- **`DB-05`:** инструкция по `git-filter-repo` и ротации секретов оформлена в `docs/HISTORY_PURGE.md` (исполняется владельцем).
- **`DB-17`:** сохранена семантика `amount=1` для артефактов + счётчик `history_rows_stacked_seen` для телеметрии стенда.

## 3. Сводная таблица пунктов Раунда 2

| ID | Статус | Коммит | Файлы | Тест (красный→зелёный) | Заметки |
|---|---|---|---|---|---|
| N3 | done | `e1abd78` | `utils/container.py` | `test_n3_container_start_discord_only` | Исправлено `hasattr(n_item, "item_names")` |
| N4 / DB-10 | done | `8e2c7c1` | `settings.py`, `history.py`, `engine.py` | `test_n4_monotonic_min_samples_default_zero_and_threshold` | Дефолт `MONOTONIC_MIN_SAMPLES=0` |
| N5 / DB-18 | done | `8e2c7c1` | `database/repositories/history.py` | `test_n5_validate_history_row_bool_and_fractional_prices` | Откат округления, сигнатура `-> bool` |
| N6 | done | `258b775` | `config/seasons.py`, `analytics/seasonality.py` | `test_n6_wrap_season_no_january_duplicate_and_current_end` | Ключи по году старта вхождения сезона; `current_end` |
| N7 / B4 / B5 | done | `99506a1` | `requirements.lock`, `Dockerfile`, `docker/entrypoint.sh`, `.pre-commit-config.yaml` | `test_n7_b4_b5_supply_chain_and_docker_configs` | SHA-256 хеши, digest образа, `entrypoint.sh`, URL pre-commit |
| N8 | done | `7e969e3` | `config/artifacts.py` | `test_n8_atomic_reload_preserves_dynamic_on_duplicate_yaml` | Очистка `_dynamic` только после полной валидации |
| N9 / DB-07 | done | `0494d52` | `history.py`, `scanner/workers.py` | `test_n9_db07_net_history_metric_and_zero_sql_on_repeat_sync` | Метрика `net = inserted - evicted`, listener 0 INSERT/DELETE |
| N10 / DB-06 | done | `9511b49` | `engine.py`, `feed.py`, `providers.py`, `container.py`, `telegram_bot.py`, `history.py`, `workers.py` | `test_n10_db06_writers_use_write_flag_and_batched_retention` | Все 15 писателей через `write=True`; батчевый retention по отдельным tx |
| DB-09 | done | `816abcf` | `settings.py`, `history.py`, `providers.py`, `workers.py`, `container.py` | `test_db09_robust_windows_flag_off_vs_on` | Флаг `ANALYTICS_USE_ROBUST_WINDOWS=false` + робастные окна |
| DB-19 | done | `b2192f6` | `tests/test_round2.py` | `test_db19_robust_avg_golden` (31 кейс) | Зафиксирован golden-набор до рефакторинга |
| N14 / 013 | done | `43b48c3` | `012_dlq_dead_at.py`, `013_drop_guard.py`, `orm.py`, `misc.py`, `preflight.py` | `test_n14_and_013_drop_guard` | `dlq.dead_at` + fail-fast guard на непустые legacy-таблицы |
| C3, D1–D6, N12, N13 | done | `2d21c9c` | `chart.py`, `filters.py`, `notify_card.py`, `client.py`, `engine.py`, `workers.py`, `logging_config.py`, `env.py`, `check_no_secrets_or_db.py`, `README.md` | `test_c3_d1_d6_n12_n13_hygiene_and_edge_cases` | Убран `finally: pass`, выровнены докстринги, `min_sample_size` в карточке, regex пароля с `/` |
| N11, B2, B6, DB-13, N2, A1 | done | `950a49f` | `tests/test_telegram.py`, `tests/test_round2.py` | `test_r11_n11_b2_b6_db13_n2_a1_regressions` | `monkeypatch` изоляция, red-дрейф схемы, SQL-listener `GROUP BY`, конкурентный upsert, паритет карточек, dip-buy кулдаун |
| N15 / DB-05 | done | HEAD | `docs/HISTORY_PURGE.md`, `.env.example`, `Makefile`, `reports/01_round2_report.md` | — | Документация, `make test-pg`, синхронизация `.env.example` |

## 4. Чеклист живой среды (§9)

- [ ] Выполнить `docs/HISTORY_PURGE.md` и ротацию секретов (владелец).
- [ ] Прогнать `make test-pg` при поднятом `postgres:16-alpine` (в локальной среде без Docker daemon PG-тест пропускается по `TEST_POSTGRES_URL`).
- [ ] Прогнать `STRESS_SECONDS=30 pytest tests/test_audit_fixes.py -k test_db06 --no-cov` на целевом диске.
- [ ] Проверить `alembic upgrade head && alembic check` на копии боевой БД перед обновлением.