# Architecture Overview (F-15, F-16)

- EXBO API (eapi.stalcraft.net) -> TokenBucket + CircuitBreaker -> scanner/engine.py -> EventBus
- database/ (SQLite WAL / PostgreSQL 16) <-> analytics/ (robust windows, seasonality)
- notify/ (Telegram, Discord, Feed) + DLQ + replay worker
- config/icons.py: single source of truth for EXBO icon URLs and curated artefact categories (F-15).
- config/settings.py: Pydantic settings with startup JSON validation (F-16) and explicit API_DEMO_MODE (F-01).
- utils/container.py: lifecycle orchestrator with bounded shutdown drain (F-03) and /metrics + /healthz HTTP server on 127.0.0.1:9100 (F-05).