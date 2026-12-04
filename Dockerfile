# syntax=docker/dockerfile:1
FROM python:3.12-slim@sha256:9358444059ed78e2975ada2c189f1c1a3144a5dab6f35bff8c981afb38946634 AS runtime

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    MPLCONFIGDIR=/tmp/matplotlib

WORKDIR /app

RUN groupadd --system app && useradd --system --gid app app

COPY requirements.lock ./
RUN pip install --no-cache-dir --require-hashes -r requirements.lock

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
COPY --chown=root:root docker/entrypoint.sh /usr/local/bin/entrypoint.sh
RUN sed -i 's/\r$//' /usr/local/bin/entrypoint.sh && chmod +x /usr/local/bin/entrypoint.sh

RUN mkdir -p /app/data /app/logs && chown -R app:app /app/data /app/logs

USER app

HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
  CMD python -c "import os,sys,time; p='/app/data/.heartbeat'; sys.exit(0 if os.path.exists(p) and time.time()-os.path.getmtime(p)<600 else 1)"

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]