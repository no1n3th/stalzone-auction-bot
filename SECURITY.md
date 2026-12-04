# Security Policy & Secrets Management (`F-02`, `F-12`)

## Secrets Inventory & Rotation
- `CLIENT_ID` / `CLIENT_SECRET`: EXBO / Stalzone API OAuth2 credentials (`eapi.stalcraft.net`). Rotate in EXBO Application Management.
- `TELEGRAM_BOT_TOKEN` / `TELEGRAM_SUBSCRIBE_SECRET`: Rotate via `@BotFather` (`/revoke`).
- `DISCORD_WEBHOOK_URL` / `DISCORD_EXTRA_WEBHOOKS_JSON`: Regenerate webhook URLs in Discord Channel Integrations.
- `NOTIFY_PROXY_URLS` / `TELEGRAM_PROXY_URLS` / `DISCORD_PROXY_URLS`: SOCKS5/HTTP proxy credentials.
- `secrets/db_password.txt`: PostgreSQL 16 password mounted via Docker secrets (`DB_PASSWORD_FILE`).

## Protections in Code & Git
1. `.gitleaks.toml` + `pre-commit` (`check-no-secrets-or-db`) block `.env`, `secrets/*`, and SQLite dumps from being staged.
2. `utils/logging_config.py` masks all configured secrets in both `structlog` events and standard library `logging.LogRecord`s.
3. Git history purge procedure for legacy leaks is documented in `docs/HISTORY_PURGE.md`.