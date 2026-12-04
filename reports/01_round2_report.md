# Отчёт по аудиту Раундов 2 и 3 · `stalzone-auction-bot` (`main`)

## 1. Гейты качества (локально)

| Гейт | Baseline (`6719c20`) | После Раунда 2 (`eb2fc0c`) | После Раунда 3 (`main`) |
|---|---|---|---|
| `ruff check .` | `All checks passed!` | `All checks passed!` | `All checks passed!` |
| `black --check .` | `89 files would be left unchanged.` | `92 files would be left unchanged.` | `94 files would be left unchanged.` |
| `mypy .` | `Success: no issues found in 46 source files` | `Success: no issues found in 46 source files` | `Success: no issues found in 47 source files` |
| `pre-commit run --all-files` | не работал (404 URL, нет пакета) | не проверялось | `4/4 Passed` |
| `pytest` | `336 passed, 1 skipped` (91.16%) | `379 passed, 1 skipped` (91.15%) | `380+ passed, 2 skipped` (≥91%) |

## 2. Реестр закрытых групп Раунда 3 (`G1`–`G8`)

| Группа / ID | Статус | Коммит | Что сделано |
|---|---|---|---|
| `G1-1`, `G1-2`, `G2-3`, `G2-4`, `G5-1` | `CLOSED` | `447fbfa` | Исправлены URL хуков в `.pre-commit-config.yaml`, удалён дублирующий `ruff-format`, добавлены `pre-commit>=3.7` и `uv>=0.5` в `requirements-dev.txt`, добавлена строгая YAML/regex-проверка |
| `G1-3` | `CLOSED` | `eb2cf1f` / `82f6e2c` | Удалён `dead_at` из `DLQRepository.mark_retry` (проставляется только в `mark_dead`), добавлены ассерты на оба метода |
| `G2-1`, `G2-2`, `G2-5` | `CLOSED` | `1ee9f9c` | В `docker/entrypoint.sh` пароль БД кодируется через `urllib.parse.quote(..., safe="")` через env, добавлен fail-fast при не-PG `DATABASE_URL` и `DB_PASSWORD_FILE`, в `Dockerfile` добавлен `sed -i 's/\r$//'`, добавлен `.gitattributes` |
| `G4-1`..`G4-5` | `CLOSED` | `b025888` | Выделен единый `utils/dbsession.py` (`write_session` / `read_session`), 4 читающих пути возвращены на `read_session`, упрощён `season.last_start(day).year`, `013_drop_guard` проверяет все непустые таблицы до любого DDL |
| `G3-1`..`G3-3`, `G5-3`, `G6-5` | `CLOSED` | `e2c1ccc` | Безопасный трёхветочный fallback в `build_lot_card_fields` (без `/0`), legacy `amulet` маппится через `icon_category_for_id`, обязательный `pytest.MonkeyPatch` в `test_telegram.py`, уточнён docstring `min_sample_size` |
| `G5-2`, `G5-4`..`G5-9` | `CLOSED` | `G5 commit` | Скрипт `scripts/freeze_golden.py` и артефакт `tests/golden/robust_avg.json` с точным `==`; полный e2e-паритет полей Discord/Telegram в `scan_item`; `B6` SQL-listener с данными в БД; PG16 конкурентные тесты; проверка `db_write_tx_duration_ms < 1000.0` |
| `G6-1`..`G6-4` | `CLOSED` | `HEAD` | Создан полный `.env.example` (все ключи из `Settings`), дополнен `docs/HISTORY_PURGE.md`, обновлены отчёты |

## 3. Решения владельца (`NEEDS-OWNER`) и окружение стенда (`PENDING`)

- **G7-1 (`DB-05` purge истории + ротация секретов):** `NEEDS-OWNER` — инструкция в `docs/HISTORY_PURGE.md`.
- **G7-2 (`DB-17` `amount > 1`):** `NEEDS-OWNER` — телеметрия собирается счётчиком `history_rows_stacked_seen`.
- **G7-3 (`DB-09` / `DB-10` флаги):** `NEEDS-OWNER` — дефолты `ANALYTICS_USE_ROBUST_WINDOWS=false`, `MONOTONIC_MIN_SAMPLES=0`.
- **G7-4 (`ПАТЧ-1` / Branch A):** подтверждена Branch A (таблицы `config_kv`, `feature_flags`, `audit_log`, `daily_rollup` удаляются при пустоте; при наличии строк `013_drop_guard` останавливает миграцию до любого DDL).
- **G7-5 (`DB-12` `AUDIT_RETENTION_DAYS`):** не требуется при Branch A (`audit_log` удалён).
- **Чеклист живой среды (`PENDING`):**
  - [ ] `make test-pg` при поднятом `postgres:16-alpine` (`TEST_POSTGRES_URL=...`)
  - [ ] `STRESS_SECONDS=30 pytest tests/test_audit_fixes.py -k db06 --no-cov`
  - [ ] `docker build .` и `docker compose -f docker-compose.yml -f docker-compose.prod.yml config`
  - [ ] `python -m database.migrate preflight && alembic upgrade head && alembic check` на копии боевой БД