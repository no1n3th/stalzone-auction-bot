.PHONY: install dev test test-pg lint typecheck check docker docker-prod

install:        ## Установить python-зависимости
pip install -r requirements.txt -r requirements-dev.txt

dev:            ## Запуск локально (SQLite)
python main.py

test:           ## Тесты с покрытием (гейт 85%)
pytest

lint:           ## ruff + black --check
ruff check . && black --check .

typecheck:      ## mypy --strict
mypy .

check: lint typecheck test  ## Все гейты качества


docker:         ## Сборка и запуск (SQLite)
docker compose up -d --build

docker-prod:    ## Сборка и запуск (PostgreSQL)
docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d --build

test-pg:        ## E2E-тесты на PostgreSQL 16 (Docker + pg_isready)
@CID=$$(docker run --rm -d -e POSTGRES_USER=stalzone -e POSTGRES_PASSWORD=stalzone -e POSTGRES_DB=stalzone -p 55432:5432 postgres:16-alpine); \
trap "docker stop $$CID >/dev/null 2>&1 || true" EXIT; \
for i in $$(seq 1 30); do docker exec $$CID pg_isready -U stalzone -d stalzone >/dev/null 2>&1 && break; sleep 1; done; \
TEST_POSTGRES_URL=postgresql+asyncpg://stalzone:stalzone@127.0.0.1:55432/stalzone pytest -m slow -k "postgresql or pg16" --no-cov