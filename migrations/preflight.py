"""Pre-flight SQL data-integrity checks prior to Alembic migrations."""

from __future__ import annotations

import logging

import sqlalchemy as sa
from sqlalchemy.engine import Connection

log = logging.getLogger("alembic.preflight")


def check_history_constraints(conn: Connection) -> dict[str, int]:
    """Count rows in auction_history violating numeric CHECK bounds."""
    insp = sa.inspect(conn)
    if "auction_history" not in insp.get_table_names():
        return {}
    checks = {
        "price_out_of_range": "price <= 0 OR price > 10000000000",
        "amount_invalid": "amount < 1",
        "quality_out_of_range": "quality < 0 OR quality > 5",
        "upgrade_out_of_range": "upgrade < 0 OR upgrade > 15",
    }
    violations: dict[str, int] = {}
    for key, expr in checks.items():
        cnt = int(
            conn.execute(sa.text(f"SELECT COUNT(*) FROM auction_history WHERE {expr}")).scalar()
            or 0
        )
        if cnt > 0:
            violations[key] = cnt
            log.warning("preflight_history_violation kind=%s count=%d", key, cnt)
    for tbl in ("config_kv", "feature_flags", "audit_log", "daily_rollup"):
        if tbl in insp.get_table_names():
            cnt = int(conn.execute(sa.text(f"SELECT COUNT(*) FROM {tbl}")).scalar() or 0)
            if cnt > 0:
                violations[f"legacy_non_empty_{tbl}"] = cnt
                log.warning("preflight_legacy_table_non_empty table=%s count=%d", tbl, cnt)
    if not violations:
        log.info("preflight_history_ok")
    return violations
