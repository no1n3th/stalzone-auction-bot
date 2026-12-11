#!/bin/sh
set -eu

if [ -n "${DB_PASSWORD_FILE:-}" ]; then
    if [ -n "${DATABASE_URL:-}" ]; then
        case "${DATABASE_URL}" in
            postgresql://*|postgresql+asyncpg://*|postgres://*) ;;
            *) echo "[entrypoint] ERROR: DB_PASSWORD_FILE is set for prod PostgreSQL, but DATABASE_URL is non-PostgreSQL (${DATABASE_URL%%://*}://...). Unset DATABASE_URL in .env for prod." >&2; exit 1 ;;
        esac
    elif [ -f "${DB_PASSWORD_FILE}" ]; then
        DB_PASS=$(tr -d '\r\n' < "${DB_PASSWORD_FILE}")
        export DB_PASS
        DATABASE_URL=$(python - <<'PY'
import os
import urllib.parse

user = os.getenv("DB_USER", "stalzone")
pwd = urllib.parse.quote(os.environ["DB_PASS"], safe="")
host = os.getenv("DB_HOST", "db")
port = os.getenv("DB_PORT", "5432")
name = os.getenv("DB_NAME", "stalzone")
print(f"postgresql+asyncpg://{user}:{pwd}@{host}:{port}/{name}")
PY
)
        export DATABASE_URL
        unset DB_PASS
    else
        echo "[entrypoint] ERROR: DB_PASSWORD_FILE (${DB_PASSWORD_FILE}) not found" >&2
        exit 1
    fi
fi

if [ "${RUN_MIGRATIONS_ON_START:-true}" = "true" ]; then
    python -m database.migrate upgrade
    export RUN_MIGRATIONS_ON_START=false
fi
exec python main.py