Stalzone Auction Bot

Асинхронный headless-бот мониторинга аукциона STALCRAFT: X: взвешенный сканер лотов по тирам ликвидности, быстрый перехват свежих лотов (FRESH_48H), кольцевой буфер истории продаж с робастной оценкой цен, рейтинг выгодности (1..20), поиск недооценённых лотов (включая промежуточные заточки +2…+14), мета-аналитика, сезонность и уведомления в Discord и Telegram.

Стек


Слой	Технологии
Ядро
	Python 3.12, asyncio + aiohttp; рендер графиков, миграции и разбор items_db — в asyncio.to_thread
БД
	SQLAlchemy 2.0 async: SQLite (aiosqlite) локально / PostgreSQL 16 (asyncpg) в проде, миграции Alembic
Discord
	Discord webhook (embed-карточка + PNG-график matplotlib Agg), очередь и DLQ с ретраями
Telegram
	aiogram 3.x: рассылка карточек и графиков, команды /subscribe, /unsubscribe, /status, /items, /last
Сеть / DPI
	Прямой доступ к Stalzone API; для уведомлений — пул SOCKS5-прокси (byedpi sidecar) и/или reverse-proxy (TELEGRAM_API_BASE_URL)
Метрики
	Prometheus client (METRICS_ENABLED, порт 9100)


Быстрый старт

Локально (Python 3.12+):
bash
python -m venv .venv
# Windows: .venv\Scripts\activate | Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # заполнить CLIENT_ID, CLIENT_SECRET, DISCORD_WEBHOOK_URL / TELEGRAM_BOT_TOKEN
python main.py
Используйте код с осторожностью.
Сервер / Docker Compose:
bash
cp .env.example .env   # задать CLIENT_ID, CLIENT_SECRET, токены и вебхук

# 1. Локально / одиночный инстанс (SQLite):
docker compose up -d --build

# 2. Локально в РФ с обходом DPI (sidecar byedpi на ports 1081-1085):
# В .env укажите: NOTIFY_PROXY_URLS=socks5://byedpi:1083
docker compose --profile byedpi up -d --build

# 3. Продакшн (PostgreSQL 16):
mkdir -p secrets && echo "strong_password" > secrets/db_password.txt
# В .env укажите: DATABASE_URL=postgresql+asyncpg://stalzone:strong_password@db:5432/stalzone
docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d --build
Используйте код с осторожностью.

Команды Telegram-бота

• /start, /help — справка по командам
• /subscribe <секрет> — подписать чат на рассылку (сообщение с секретом удаляется автоматически; лимит 5 неудачных попыток за 15 минут)
• /unsubscribe — отписать чат от рассылки
• /status — аптайм, счётчики сканера, размеры очередей и состояние DLQ (только для подписчиков)
• /items — список отслеживаемых предметов из config/artifacts.yaml (только для подписчиков)
• /last [N] — последние N уведомлений (только для подписчиков)

Проверка качества

bash
pip install -r requirements-dev.txt
ruff check . && black --check . && mypy .    # линтеры, строгая типизация
pytest                                       # прогон тестов с порогом покрытия 85%
Используйте код с осторожностью.

Структура

• api/ — клиент Stalzone API и синхронизация stalzone-database
• scanner/ — фильтры лотов, рейтинг выгодности, взвешенный планировщик, быстрый цикл fresh_48h и фоновые воркеры
• analytics/ — робастная оценка цен, мета-правила (дамп/выход/вход), сезонность, дайджесты и прогноз
• database/ — ORM-модели, репозитории, кольцевой буфер истории
• migrations/ — миграции Alembic
• notify/ — Discord webhook, Telegram-бот, ротатор прокси, очередь и DLQ
• config/ — settings.py, artifacts.yaml, seasons.yaml (hot reload)
• utils/ — AppContainer, TokenBucket, CircuitBreaker, графики (chart.py), логирование с маскированием секретов

Безопасность

Все секреты задаются только через .env и secrets/db_password.txt (см. .env.example). Никогда не коммитьте .env, secrets/, data/*.db* и logs/. Если секреты попали в репозиторий или логи, обязательно перевыпустите CLIENT_SECRET, токен Telegram-бота, TELEGRAM_SUBSCRIBE_SECRET и Discord webhook.