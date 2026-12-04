#!/bin/sh
set -eu

if [ -n "${DB_PASSWORD_FILE:-}" ]; then
    if [ -n "${DATABASE_URL:-}" ]; then
        case "${DATABASE_URL}" in
            postgresql://*|postgresql+asyncpg://*|postgres://*) ;;
            *) echo "[entrypoint] ERROR: DB_PASSWORD_FILE is set for prod PostgreSQL, but DATABASE_URL is non-PostgreSQL (${DATABASE_URL%%://*}://...). Unset DATABASE_URL in .env for prod." >&2; exit 1 ;;
        esac
    elif [ -f "${DB_PASSWORD_FILE}" ]; then
        export DB_PASS=$(tr -d '\r\n' < "${DB_PASSWORD_FILE}")
        DATABASE_URL=$(python -c 'import os, urllib.parse as u; p = u.quote(os.environ["DB_PASS"], safe=""); print(f"postgresql+asyncpg://{os.getenv(\"DB_USER\",\"stalzone\")}:{p}@{os.getenv(\"DB_HOST\",\"db\")}:{os.getenv(\"DB_PORT\",\"5432\")}/{os.getenv(\"DB_NAME\",\"stalzone\")}")')
        export DATABASE_URL
        unset DB_PASS
    fi
fi

exec python main.py
