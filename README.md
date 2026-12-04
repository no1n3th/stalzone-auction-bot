# Stalzone Auction Bot

Асинхронный headless-бот мониторинга аукциона **STALCRAFT: X**: взвешенный сканер лотов по тирам ликвидности, кольцевой буфер истории продаж, поиск недооценённых лотов (включая промежуточные заточки +2…+14), мета-аналитика, сезонность и уведомления в **Discord** и **Telegram**.

## Стек

| Слой | Технологии |
|---|---|
| Ядро | Python 3.12, `asyncio` + `aiohttp`; рендер графиков, миграции и разбор `items_db` — в `asyncio.to_thread` |
| БД | SQLAlchemy 2.0 async: SQLite (`aiosqlite`) локально / PostgreSQL (`asyncpg`) в проде, миграции Alembic |
| Discord | Discord webhook (Jinja2-шаблон + PNG-график matplotlib Agg), очередь и DLQ с ретраями |
| Telegram | `aiogram` 3.x: рассылка карточек и графиков, команды `/subscribe`, `/unsubscribe`, `/status`, `/items`, `/last` |
| Метрики | Prometheus client (`METRICS_ENABLED`) |

## Быстрый старт

**Локально (Python 3.12+):**
```bash
python -m venv .venv
# Windows: .venv\Scripts\activate | Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # заполнить CLIENT_ID, CLIENT_SECRET, DISCORD_WEBHOOK_URL / TELEGRAM_BOT_TOKEN
python main.py
```

**Сервер (Docker Compose):**
```bash
cp .env.example .env   # задать CLIENT_ID, CLIENT_SECRET и DB_PASSWORD (для PostgreSQL)
docker compose up -d --build                                       # SQLite
# или с PostgreSQL:
docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d --build
# опционально с sidecar-proxy byedpi (только для Discord/Telegram):
docker compose --profile byedpi up -d --build
```

## Команды Telegram-бота

- `/start`, `/help` — справка по командам
- `/subscribe <секрет>` — подписать чат на рассылку (сообщение с секретом удаляется автоматически; лимит 5 неудачных попыток за 15 минут)
- `/unsubscribe` — отписать чат от рассылки
- `/status` — аптайм, счётчики сканера и размеры очередей (только для подписчиков)
- `/items` — список отслеживаемых предметов (только для подписчиков)
- `/last [N]` — последние N уведомлений (только для подписчиков)

## Проверка качества

```bash
pip install -r requirements-dev.txt
ruff check . && black --check . && mypy .    # линтеры, строгая типизация
pytest                                       # прогон тестов с порогом покрытия 85%
```

## Структура

- `api/` — клиент Stalzone API и синхронизация `stalzone-database`
- `scanner/` — фильтры лотов, взвешенный планировщик, движок сканирования и фоновые воркеры
- `analytics/` — мета-правила (дамп/выход/вход), сезонность, дайджесты и прогноз
- `database/` — ORM-модели, репозитории, кольцевой буфер истории
- `migrations/` — миграции Alembic
- `notify/` — Discord webhook, Telegram-бот, очередь и DLQ
- `config/` — `settings.py`, `artifacts.yaml`, `seasons.yaml` (hot reload)
- `utils/` — `AppContainer`, `TokenBucket`, `CircuitBreaker`, графики (`chart.py`), логирование с маскированием секретов

## Безопасность

Все секреты задаются только через `.env` (см. `.env.example`). Никогда не коммитьте `.env`, `data/*.db*` и `logs/`. Если секреты попали в архив или логи, обязательно перевыпустите `CLIENT_SECRET`, токен Telegram-бота, `TELEGRAM_SUBSCRIBE_SECRET` и Discord webhook.
