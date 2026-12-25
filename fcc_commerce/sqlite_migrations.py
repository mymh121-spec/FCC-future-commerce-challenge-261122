"""SQLite 스키마 버전 관리, 무결성 검사(PRAGMA integrity_check) 및 온라인 백업 유틸리티."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from pydantic import BaseModel, Field
from sqlalchemy import func, select, text

from fcc_commerce.repository import Base, CommerceDatabase

CURRENT_SCHEMA_VERSION = 3

MIGRATIONS: tuple[tuple[int, str], ...] = (
    (1, "초기 주문·승인·결제시도·웹훅·배송·환불·반복구매·제휴정산 스키마"),
    (2, "가격 관측 이력(price_observations) 및 목표가 알림(price_alert_rules) 테이블 추가"),
    (3, "내구성 스케줄러(scheduled_jobs) 및 KMS 키 회전 감사(key_rotation_audits) 테이블 추가"),
)


class DatabaseHealthReport(BaseModel):
    schema_version: int
    integrity_ok: bool
    integrity_detail: str
    table_counts: dict[str, int] = Field(default_factory=dict)


def ensure_migrations(db: CommerceDatabase) -> int:
    """schema_migrations 테이블을 생성하고 미적용 버전을 멱등적으로 기록한다."""
    now_iso = datetime.now(timezone.utc).isoformat()
    with db.engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE IF NOT EXISTS schema_migrations ("
                "version INTEGER PRIMARY KEY, description TEXT NOT NULL, applied_at TEXT NOT NULL)"
            )
        )
        applied = {row[0] for row in conn.execute(text("SELECT version FROM schema_migrations")).fetchall()}
        for ver, desc in MIGRATIONS:
            if ver not in applied:
                conn.execute(
                    text("INSERT INTO schema_migrations(version, description, applied_at) VALUES (:v, :d, :t)"),
                    {"v": ver, "d": desc, "t": now_iso},
                )
        row = conn.execute(text("SELECT COALESCE(MAX(version), 0) FROM schema_migrations")).fetchone()
        return int(row[0]) if row else 0


def check_database_health(db: CommerceDatabase) -> DatabaseHealthReport:
    """스키마 버전, SQLite 무결성 검사 및 주요 테이블 건수를 점검한다."""
    version = ensure_migrations(db)
    tables = (
        "orders",
        "approvals",
        "payment_attempts",
        "webhook_events",
        "shipments",
        "refunds",
        "recurring_plans",
        "affiliate_ledger",
        "price_observations",
        "price_alert_rules",
        "scheduled_jobs",
        "key_rotation_audits",
    )
    counts: dict[str, int] = {}
    with db.engine.connect() as conn:
        if db.dialect_name == "sqlite":
            integ = conn.execute(text("PRAGMA integrity_check")).fetchone()
            detail = str(integ[0]) if integ else "unknown"
        else:
            ping = conn.execute(text("SELECT 1")).fetchone()
            detail = "ok" if ping and ping[0] == 1 else "ping_failed"
        for tbl in tables:
            cnt = conn.execute(select(func.count()).select_from(Base.metadata.tables[tbl])).fetchone()
            counts[tbl] = int(cnt[0]) if cnt else 0
    return DatabaseHealthReport(
        schema_version=version,
        integrity_ok=(detail.lower() == "ok"),
        integrity_detail=detail,
        table_counts=counts,
    )


def backup_sqlite_file(source_db: Path, backup_path: Path) -> Path:
    """SQLite 온라인 백업 API로 운영 DB 스냅샷을 안전하게 복제한다."""
    backup_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(source_db)) as src, closing(sqlite3.connect(backup_path)) as dst:
        src.backup(dst)
    return backup_path
