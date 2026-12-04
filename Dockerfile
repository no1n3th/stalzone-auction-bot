# syntax=docker/dockerfile:1
FROM python:3.12-slim AS runtime

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    MPLCONFIGDIR=/tmp/matplotlib

WORKDIR /app

RUN groupadd --system app && useradd --system --gid app app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY --chown=root:root config ./config
COPY --chown=root:root database ./database
COPY --chown=root:root migrations ./migrations
COPY --chown=root:root models ./models
COPY --chown=root:root scanner ./scanner
COPY --chown=root:root analytics ./analytics
COPY --chown=root:root api ./api
COPY --chown=root:root notify ./notify
COPY --chown=root:root metrics ./metrics
COPY --chown=root:root utils ./utils
COPY --chown=root:root templates ./templates
COPY --chown=root:root alembic.ini main.py ./

RUN mkdir -p /app/data /app/logs && chown -R app:app /app/data /app/logs

USER app

HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
  CMD python -c "import os,sys,time; p='/app/data/.heartbeat'; sys.exit(0 if os.path.exists(p) and time.time()-os.path.getmtime(p)<600 else 1)"

CMD ["sh", "-c", "if [ -z \"${DATABASE_URL:-}\" ] && [ -n \"${DB_PASSWORD_FILE:-}\" ] && [ -f \"${DB_PASSWORD_FILE}\" ]; then DB_PASS=$(tr -d '\\r\\n' < \"${DB_PASSWORD_FILE}\"); export DATABASE_URL=\"postgresql+asyncpg://${DB_USER:-stalzone}:${DB_PASS}@${DB_HOST:-db}:${DB_PORT:-5432}/${DB_NAME:-stalzone}\"; fi; exec python main.py"]
