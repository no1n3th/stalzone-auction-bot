#!/bin/sh
set -eu

if [ -z "${DATABASE_URL:-}" ] && [ -n "${DB_PASSWORD_FILE:-}" ] && [ -f "${DB_PASSWORD_FILE}" ]; then
    DB_PASS=$(tr -d '\r\n' < "${DB_PASSWORD_FILE}")
    export DATABASE_URL="postgresql+asyncpg://${DB_USER:-stalzone}:${DB_PASS}@${DB_HOST:-db}:${DB_PORT:-5432}/${DB_NAME:-stalzone}"
fi

exec python main.py