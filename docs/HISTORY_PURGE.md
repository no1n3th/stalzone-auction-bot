# Очистка истории Git от дампов БД и ротация секретов (DB-05)

## 1. Очистка истории репозитория (`git-filter-repo`)
Перед запуском сделайте резервную копию клона репозитория (`git clone --mirror`).

```bash
pip install git-filter-repo
git filter-repo --invert-paths \
  --path-glob 'data/*.db' \
  --path-glob 'data/*.db-*' \
  --path-glob 'data/*.bak*' \
  --path '.env'
git reflog expire --expire=now --all
git gc --prune=now --aggressive
git push --force --all
git push --force --tags
```

## 2. Ротация скомпрометированных секретов
1. Перевыпустить `CLIENT_SECRET` в EXBO / Stalzone API Management (`/newapp`).
2. Отозвать `TELEGRAM_BOT_TOKEN` через `/revoke` в `@BotFather` и сгенерировать новый `TELEGRAM_SUBSCRIBE_SECRET`.
3. Пересоздать вебхуки Discord (`DISCORD_WEBHOOK_URL`, `DISCORD_EXTRA_WEBHOOKS_JSON`).
4. Сменить пароли прокси (`NOTIFY_PROXY_URLS`) и пароль PostgreSQL (`secrets/db_password.txt`).
5. Проверить логи `logs/bot.log*` на отсутствие старых учётных данных.