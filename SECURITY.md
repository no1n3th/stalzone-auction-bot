# Security Policy & Secrets Management (`F-02`, `F-12`)

## Secrets Inventory & Rotation
- `CLIENT_ID` / `CLIENT_SECRET`: EXBO / Stalzone API OAuth2 credentials (`eapi.stalcraft.net`). Rotate in EXBO Application Management.
- `TELEGRAM_BOT_TOKEN` / `TELEGRAM_SUBSCRIBE_SECRET`: Rotate via `@BotFather` (`/revoke`).
- `DISCORD_WEBHOOK_URL` / `DISCORD_EXTRA_WEBHOOKS_JSON`: Regenerate webhook URLs in Discord Channel Integrations.
- `NOTIFY_PROXY_URLS` / `TELEGRAM_PROXY_URLS` / `DISCORD_PROXY_URLS`: SOCKS5/HTTP proxy credentials.
- `secrets/db_password.txt`: PostgreSQL 16 password mounted via Docker secrets (`DB_PASSWORD_FILE`). **WARNING (SEC-05):** this file currently holds a concrete password in the working tree and in repository archives. It MUST be rotated and NEVER shipped or committed. Never print its value — scanners and logs report counts/paths only.

## Protections in Code & Git
1. Revision-pinned `gitleaks` pre-commit hook + CI step (quality job, before lint) enforce `.gitleaks.toml`; the local `check-no-secrets-or-db` hook blocks `.env`, `secrets/*` and SQLite dumps from being staged AND scans staged text CONTENT with the shared `utils.logging_config` patterns plus settings-key assignment lines (binaries/oversized files skipped; the guard fails CLOSED on git errors). `scripts/scan_db_secrets.py` is read-only (SQLite `mode=ro` URI / PG `SET TRANSACTION READ ONLY`), streams in bounded batches and now exits non-zero when hits exist (0=clean, 1=hits, 2=scanner error).
2. `utils/logging_config.py` masks all configured secrets in both `structlog` events and standard library `logging.LogRecord`s.
3. Git history purge procedure for legacy leaks is documented in `docs/HISTORY_PURGE.md`.