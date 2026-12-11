# Operations Runbook (F-03, F-05, F-20, F-23)

## Health and Metrics Endpoints
- GET http://127.0.0 returns 200 {"ok": true, "db": true, "scan_fresh": true} or 503 when DB is disconnected or scans stalled > 600s.
- GET http://127.0.0 Prometheus text exposition (stalzone_lots_fetched, stalzone_scan_duration_seconds, stalzone_dlq_pending, stalzone_memory_headroom_mb).

## Docker Production Deployment
1. Ensure DATABASE_URL is unset in .env and secrets/db_password.txt exists (G2-8).
2. Start: docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d --build
3. stop_grace_period: 60s allows scanner and sender drain (SHUTDOWN_GRACE_SEC=45) and DLQ persistence before SIGKILL.
4. OOM watchdog triggers clean restart after 3 consecutive samples below OOM_WATCHDOG_MB (F-23).
5. SQLite mode supports strictly a single writer process in production (use PostgreSQL 16 for multi-process deployments).
