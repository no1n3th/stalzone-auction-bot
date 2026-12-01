# Stalzone Bot v3

Асинхронная система мониторинга аукциона **STALCRAFT: X**: сканер лотов, история продаж, поиск недооценённых лотов (включая средние заточки +2…+14), мета-аналитика, сезонность, уведомления в Discord и веб-панель с кабинетом трейдера.

## Стек

| Слой | Технологии |
|---|---|
| Ядро | Python 3.12, полностью async (asyncio); блокирующие вызовы — в thread pool |
| Web API | FastAPI, Pydantic v2 (автогенерация OpenAPI: Swagger UI на `/docs`) |
| БД | SQLAlchemy 2.0 async: SQLite (aiosqlite) локально / PostgreSQL (asyncpg) на сервере, Alembic-миграции |
| Фронтенд | SPA: React 18 + Vite + TypeScript + Tailwind (готовая сборка лежит в `web/static/spa`) |
| Лайв-лента | WebSocket `/api/ws/feed` |
| Уведомления | Discord webhook (Jinja2-шаблон + PNG-график matplotlib), DLQ с повторной отправкой |

## Быстрый старт

Подробный гайд — в [RUNBOOK.md](RUNBOOK.md). Кратко:

**Windows / локально (нужен только Python 3.12+):**
```bat
python -m venv .venv && .venv\Scripts\activate
pip install -r requirements.txt
copy .env.example .env   :: вписать CLIENT_ID / CLIENT_SECRET
python main.py
```
Открыть http://localhost:8080 — первая регистрация даёт права администратора.

**Сервер (Docker):**
```bash
cp .env.example .env     # вписать CLIENT_ID / CLIENT_SECRET
docker compose up -d --build                       # SQLite
# или с PostgreSQL:
docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d --build
```

## Проверка качества

```bash
pip install -r requirements-dev.txt
ruff check . && black --check . && mypy .    # линтеры, строгая типизация
pytest                                       # 222 теста, порог покрытия 85%
```

## Структура

- `scanner/` — фильтры лотов, взвешенный планировщик, движок сканирования
- `analytics/` — мета-правила (дамп/выход/вход), сезонность, дайджесты и прогноз
- `database/` — ORM, репозитории, кольцевой буфер истории
- `deals/` — кабинет трейдера: сделки, математика профита, optimistic locking
- `web/` — FastAPI-роутеры, схемы, SPA-статика
- `config/` — `settings.py`, `artifacts.yaml`, `seasons.yaml` (hot reload)
- `frontend/` — исходники React SPA (пересборка: `cd frontend && npm ci && npm run build`)

Ключевые архитектурные решения — в [DECISIONS.md](DECISIONS.md), история изменений — в [CHANGELOG.md](CHANGELOG.md).

## Безопасность

Все секреты задаются только через `.env` (см. `.env.example` — там плейсхолдеры, а не реальные значения). Никогда не коммитьте `.env` и не переиспользуйте учётные данные, которые где-либо публиковались: перевыпустите `CLIENT_ID`/`CLIENT_SECRET` у EXBO и вебхуки Discord.
