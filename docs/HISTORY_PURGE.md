# Очистка истории Git от дампов БД и ротация секретов (DB-05)

> **Статус:** исполняется вручную владельцем репозитория (`NEEDS-OWNER`).

## 1. Инвентаризация скомпрометированных путей
Перед очисткой проверьте все ветки и теги на наличие дампов БД, кэшей и `.env`:
```bash
git log --all --stat -- 'data/*.db' 'data/*.db-*' 'data/*.bak*' '.env'
```

## 2. Снятие кэшей из индекса (если отслеживались)
```bash
git rm --cached --ignore-unmatch data/items_db.json data/items_db_sha.json data/items_db_sha.etag
```

## 3. Очистка истории репозитория (`git-filter-repo`)
Перед запуском сделайте резервную копию клона (`git clone --mirror`).
```bash
pip install git-filter-repo
git filter-repo --invert-paths \
  --path-glob 'data/*.db' \
  --path-glob 'data/*.db-*' \
  --path-glob 'data/*.bak*' \
  --path '.env'
git reflog expire --expire=now --all
git gc --prune=now --aggressive
```

## 4. Верификация чистоты истории и форс-пуш
```bash
# Должно вернуть пустой вывод:
git log --all -- 'data/*.db' 'data/*.db-*' 'data/*.bak*' '.env'

git push --force --all
git push --force --tags
```

## 5. Клоны, форки, PR и кэши GitHub
1. Попросите всех участников удалить старые локальные клоны и сделать свежий `git clone`.
2. Если репозиторий публичный или имеет форки/PR на GitHub — обратитесь в **GitHub Support** для очистки серверных blob-кэшей и диффов PR по старым SHA коммитов.

## 6. Ротация всех скомпрометированных секретов
1. Перевыпустить `CLIENT_SECRET` в EXBO / Stalzone API Management (`/newapp`).
2. Отозвать `TELEGRAM_BOT_TOKEN` через `/revoke` в `@BotFather` и сгенерировать новый `TELEGRAM_SUBSCRIBE_SECRET`.
3. Пересоздать вебхуки Discord (`DISCORD_WEBHOOK_URL`, `DISCORD_EXTRA_WEBHOOKS_JSON`).
4. Сменить пароли прокси (`NOTIFY_PROXY_URLS`) и пароль PostgreSQL (`secrets/db_password.txt`).
5. Проверить логи `logs/bot.log*` на отсутствие старых учётных данных.
6. Запустите read-only сканер `dlq` и `meta_state` на остатки секретов (коды выхода: 0 — чисто, 1 — найдены секреты, 2 — ошибка сканера): `python scripts/scan_db_secrets.py`. Сканер использует общие паттерны из `utils/logging_config`, работает строго в режиме только для чтения (SQLite `mode=ro`, PostgreSQL `SET TRANSACTION READ ONLY`) и печатает только счётчики.

## Примечание SEC-05: `secrets/db_password.txt`
Файл `secrets/db_password.txt` содержит **конкретный пароль** в рабочем дереве и в архивах
истории Git. После очистки истории его **обязательно ротировать** (сменить пароль PostgreSQL
и пересобрать Docker-секрет); файл **никогда не должен поставляться** в образах/архивах.
Значение пароля нельзя печатать ни в логах, ни в отчётах сканеров — фиксируются только пути/счётчики.
