# Security Policy & Secrets Management (`F-02`, `F-12`)

## Secrets Inventory & Rotation
- `CLIENT_ID` / `CLIENT_SECRET`: EXBO / Stalzone API OAuth2 credentials (`eapi.stalcraft.net`). Rotate in EXBO Application Management.
- `TELEGRAM_BOT_TOKEN` / `TELEGRAM_SUBSCRIBE_SECRET`: Rotate via `@BotFather` (`/revoke`).
- `DISCORD_WEBHOOK_URL` / `DISCORD_EXTRA_WEBHOOKS_JSON`: Regenerate webhook URLs in Discord Channel Integrations.
- `NOTIFY_PROXY_URLS` / `TELEGRAM_PROXY_URLS` / `DISCORD_PROXY_URLS`: SOCKS5/HTTP proxy credentials.
- `secrets/db_password.txt`: PostgreSQL 16 password mounted via Docker secrets (`DB_PASSWORD_FILE`).
  **WARNING:** this file holds a concrete password in the working tree (git-ignored) and may persist in
  old clones/archives/backups. It MUST be rotated (see `docs/HISTORY_PURGE.md`) and MUST never be
  committed, shipped in images/artifacts, or printed in logs/reports.

## Protections in Code & Git
1. `pre-commit` runs a revision-pinned **gitleaks** hook (`v8.24.3`, config `.gitleaks.toml`) plus
   `check-no-secrets-or-db`, which blocks `.env`, `secrets/*`, and SQLite dumps by path AND scans staged
   text CONTENT with the shared `utils/logging_config` patterns plus settings-key assignment lines
   (binaries and >1MB files are skipped). The guard fails CLOSED: any git error aborts the commit.
2. CI (`quality` job) runs the same pinned gitleaks version with `.gitleaks.toml` before lint.
3. `utils/logging_config.py` masks all configured secrets in both `structlog` events and standard library
   `logging.LogRecord`s (final formatted string, including tracebacks and stack info) via a live secret
   registry (`refresh_secrets`) that survives secret rotation.
4. `scripts/scan_db_secrets.py` scans `dlq`/`meta_state` READ-ONLY (SQLite `mode=ro`, PostgreSQL
   `SET TRANSACTION READ ONLY`) in bounded batches and reports counts only. **Exit codes: 1 when any
   secret hit is found, 0 when clean** (previously always 0) — hooks/CI can gate on it.
5. Git history purge procedure for legacy leaks is documented in `docs/HISTORY_PURGE.md`.