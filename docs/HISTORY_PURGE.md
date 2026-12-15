# Очистка истории Git от дампов БД и ротация секретов (DB-05)

> **Статус:** исполняется вручную владельцем репозитория (`NEEDS-OWNER`).

> **ВНИМАНИЕ — `secrets/db_password.txt`:** файл содержит КОНКРЕТНЫЙ пароль PostgreSQL в рабочем
> дереве (git-ignored) и мог сохраниться в старых клонах, архивах и бэкапах. Пароль ОБЯЗАТЕЛЬНО
> ротировать (сменить на сервере БД и обновить файл локально). Файл НИКОГДА не коммитить, не включать
> в образы/артефакты и не печатать его значение в логах/отчётах.

## 1. Инвентаризация скомпрометированных путей
Перед очисткой проверьте все ветки и теги на наличие дампов БД, кэшей, `.env` и файла пароля БД:
```bash
git log --all --stat -- 'data/*.db' 'data/*.db-*' 'data/*.bak*' '.env' 'secrets/db_password.txt'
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
  --path '.env' \
  --path 'secrets/db_password.txt'
git reflog expire --expire=now --all
git gc --prune=now --aggressive
```

## 4. Верификация чистоты истории и форс-пуш
```bash
# Должно вернуть пустой вывод:
git log --all -- 'data/*.db' 'data/*.db-*' 'data/*.bak*' '.env' 'secrets/db_password.txt'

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
4. Сменить пароли прокси (`NOTIFY_PROXY_URLS`) и ОБЯЗАТЕЛЬНО ротировать пароль PostgreSQL:
   `secrets/db_password.txt` содержит конкретный пароль в рабочем дереве/архивах — сменить его на
   сервере БД, обновить файл локально, никогда не коммитить и не печатать значение.
5. Проверить логи `logs/bot.log*` на отсутствие старых учётных данных.
6. Запустить read-only сканер таблиц `dlq` и `meta_state` на остаточные секреты (только счётчики,
   без вывода значений): `python scripts/scan_db_secrets.py`. Код возврата 1 — найдены совпадения
   (требуется ротация), 0 — чисто.
