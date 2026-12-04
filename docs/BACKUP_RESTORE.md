# Резервное копирование и восстановление (SQLite и PostgreSQL 16)

## 1. SQLite (`docker compose --profile backup`)
- Контейнер `stalzone-backup` использует предсобранный образ `docker/backup-sqlite/Dockerfile` (без сетевого `apk add` при старте) и монтирует том `stalzone-data:/data` в режиме чтения-записи (необходимо для WAL/shm-файлов SQLite).
- Снимок создаётся атомарно командой `VACUUM INTO '/backups/stalzone_YYYYMMDD_HHMMSS.db'`, после чего проверяется через `PRAGMA integrity_check;`. Ротация оставляет 15 последних копий.
- **Восстановление:**
  1. Остановить бота: `docker compose stop stalzone`
  2. Проверить копию: `sqlite3 /backups/stalzone_YYYYMMDD_HHMMSS.db "PRAGMA integrity_check;"`
  3. Скопировать файл на место `/app/data/stalzone.db` (предварительно удалив старые `stalzone.db-wal` и `stalzone.db-shm`).
  4. Запустить бота: `docker compose up -d stalzone`

## 2. PostgreSQL 16 (`docker-compose.prod.yml --profile backup-pg`)
- Секрет пароля БД хранится в `./secrets/db_password.txt` (в `.gitignore`) и монтируется в `/run/secrets/db_password`.
- Sidecar `backup-pg` выполняет `pg_dump -Fc` и верифицирует архив через `pg_restore --list`.
- **Восстановление:**
  1. Остановить бота: `docker compose -f docker-compose.yml -f docker-compose.prod.yml stop stalzone`
  2. Восстановить дамп: `pg_restore --clean --if-exists -U stalzone -d stalzone /backups/stalzone_pg_YYYYMMDD_HHMMSS.dump`
  3. Запустить бота: `docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d stalzone`
