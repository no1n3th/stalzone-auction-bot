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

# Backend source
COPY config ./config
COPY database ./database
COPY migrations ./migrations
COPY models ./models
COPY scanner ./scanner
COPY analytics ./analytics
COPY api ./api
COPY notify ./notify
COPY metrics ./metrics
COPY utils ./utils
COPY templates ./templates
COPY data/items_db.json ./data/items_db.json
COPY alembic.ini main.py ./

RUN mkdir -p /app/data /app/logs && chown -R app:app /app

USER app

CMD ["python", "main.py"]
