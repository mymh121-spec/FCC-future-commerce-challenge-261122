"""SQLAlchemy 2.0 기반 주문·일회성 승인·결제 시도·웹훅·배송·통관·환불·반복 구매 영구 저장소."""

from __future__ import annotations

import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    create_engine,
    event,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker
from sqlalchemy.pool import StaticPool


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class OrderRecord(Base):
    __tablename__ = "orders"

    order_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    buyer_id: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    quote_id: Mapped[str] = mapped_column(String(128), nullable=False)
    quote_version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    product_key: Mapped[str] = mapped_column(String(128), nullable=False)
    title: Mapped[str] = mapped_column(String(512), nullable=False)
    seller: Mapped[str] = mapped_column(String(256), nullable=False)
    quantity: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    currency: Mapped[str] = mapped_column(String(16), default="KRW", nullable=False)
    amount_minor: Mapped[int] = mapped_column(Integer, nullable=False)
    total_krw: Mapped[int] = mapped_column(Integer, nullable=False)
    points_used_krw: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    payment_route: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="PENDING_APPROVAL", nullable=False)
    is_affiliated: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    commission_bps: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow, nullable=False
    )


class ApprovalRecord(Base):
    """일회성 구매 승인. 원문 토큰은 절대 저장하지 않고 SHA-256 해시만 보관한다."""

    __tablename__ = "approvals"

    approval_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    buyer_id: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    order_id: Mapped[str] = mapped_column(ForeignKey("orders.order_id"), index=True, nullable=False)
    approval_version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    quote_version: Mapped[int] = mapped_column(Integer, nullable=False)
    payment_route: Mapped[str] = mapped_column(String(64), nullable=False)
    currency: Mapped[str] = mapped_column(String(16), nullable=False)
    max_krw_limit: Mapped[int] = mapped_column(Integer, nullable=False)
    max_points_limit: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    max_uses: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    used_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="ACTIVE", nullable=False)  # ACTIVE|CONSUMED|REVOKED|EXPIRED
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)


class PaymentAttemptRecord(Base):
    """결제 요청 전송 전 먼저 저장되는 시도 기록. 유일성 제약으로 중복 결제를 원천 차단한다."""

    __tablename__ = "payment_attempts"

    attempt_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    order_id: Mapped[str] = mapped_column(ForeignKey("orders.order_id"), index=True, nullable=False)
    buyer_id: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    approval_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    idempotency_key: Mapped[str] = mapped_column(String(128), unique=True, nullable=False)
    recurring_cycle_key: Mapped[str | None] = mapped_column(String(128), unique=True, nullable=True)
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    amount_minor: Mapped[int] = mapped_column(Integer, nullable=False)
    currency: Mapped[str] = mapped_column(String(16), nullable=False)
    tx_id: Mapped[str | None] = mapped_column(String(128), index=True, nullable=True)
    status: Mapped[str] = mapped_column(String(32), default="INITIATED", nullable=False)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow, nullable=False
    )


class WebhookEventRecord(Base):
    """결제사 알림 중복 제거용 이벤트 테이블."""

    __tablename__ = "webhook_events"
    __table_args__ = (UniqueConstraint("provider", "event_id", name="uq_webhook_provider_event"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    event_id: Mapped[str] = mapped_column(String(128), nullable=False)
    order_id: Mapped[str] = mapped_column(String(64), nullable=False)
    tx_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    payload_json: Mapped[str] = mapped_column(Text, nullable=False)
    processed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)


class ShipmentRecord(Base):
    __tablename__ = "shipments"

    shipment_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    buyer_id: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    route_type: Mapped[str] = mapped_column(String(32), nullable=False)  # domestic | direct | forwarder_consolidated
    forwarder_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    tracking_no: Mapped[str | None] = mapped_column(String(128), nullable=True)
    status: Mapped[str] = mapped_column(String(32), default="PREPARING", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)


class ShipmentItemRecord(Base):
    """여러 주문을 하나의 합배송으로 묶거나, 한 주문을 여러 배송으로 분할하는 연결 테이블."""

    __tablename__ = "shipment_items"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    shipment_id: Mapped[str] = mapped_column(ForeignKey("shipments.shipment_id"), index=True, nullable=False)
    order_id: Mapped[str] = mapped_column(ForeignKey("orders.order_id"), index=True, nullable=False)
    quantity: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="ACTIVE", nullable=False)  # ACTIVE | REFUNDED


class RefundRecord(Base):
    __tablename__ = "refunds"

    refund_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    order_id: Mapped[str] = mapped_column(ForeignKey("orders.order_id"), index=True, nullable=False)
    buyer_id: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    tx_id: Mapped[str] = mapped_column(String(128), nullable=False)
    amount_minor: Mapped[int] = mapped_column(Integer, nullable=False)
    currency: Mapped[str] = mapped_column(String(16), nullable=False)
    reason: Mapped[str] = mapped_column(String(256), nullable=False)
    is_partial: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    shipment_item_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    status: Mapped[str] = mapped_column(String(32), default="COMPLETED", nullable=False)
    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class RecurringPlanRecord(Base):
    """반복 구매 위임 및 승인 버전(낙관적 잠금) 테이블."""

    __tablename__ = "recurring_plans"

    plan_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    buyer_id: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    product_key: Mapped[str] = mapped_column(String(128), nullable=False)
    title: Mapped[str] = mapped_column(String(512), nullable=False)
    seller: Mapped[str] = mapped_column(String(256), nullable=False)
    interval_days: Mapped[int] = mapped_column(Integer, default=30, nullable=False)
    max_krw_per_cycle: Mapped[int] = mapped_column(Integer, nullable=False)
    max_points_per_cycle: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    approval_version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="ACTIVE", nullable=False)  # ACTIVE | PAUSED | CANCELLED
    next_cycle_number: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    one_off_hold_cycle: Mapped[int | None] = mapped_column(Integer, nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow, nullable=False
    )


class AffiliateLedgerRecord(Base):
    """thinking.md 수익 모델(구매 확정 수수료 및 취소·부분 환불 차감 정산) 원장."""

    __tablename__ = "affiliate_ledger"

    ledger_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    order_id: Mapped[str] = mapped_column(ForeignKey("orders.order_id"), unique=True, nullable=False)
    seller: Mapped[str] = mapped_column(String(256), nullable=False)
    gross_krw: Mapped[int] = mapped_column(Integer, nullable=False)
    refunded_krw: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    commission_bps: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    net_commission_krw: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="CONFIRMED", nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow, nullable=False
    )


class AuditLogRecord(Base):
    """감사 로그 (인증 토큰·비밀정보 원문 제외)."""

    __tablename__ = "audit_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    buyer_id: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    order_id: Mapped[str | None] = mapped_column(String(64), index=True, nullable=True)
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    summary: Mapped[str] = mapped_column(String(512), nullable=False)
    details_json: Mapped[str] = mapped_column(Text, default="{}", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)


class PriceObservationRecord(Base):
    """thinking.md: 상품별 가격·도착일 관측 이력(append-only)."""

    __tablename__ = "price_observations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    product_key: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    title: Mapped[str] = mapped_column(String(512), nullable=False)
    seller: Mapped[str] = mapped_column(String(256), nullable=False)
    market: Mapped[str] = mapped_column(String(16), default="KR", nullable=False)
    currency: Mapped[str] = mapped_column(String(16), default="KRW", nullable=False)
    amount_minor: Mapped[int] = mapped_column(Integer, nullable=False)
    total_krw: Mapped[int] = mapped_column(Integer, nullable=False)
    arrival_days: Mapped[int | None] = mapped_column(Integer, nullable=True)
    source_ref: Mapped[str] = mapped_column(String(128), default="catalog", nullable=False)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)


class PriceAlertRuleRecord(Base):
    """thinking.md: 구매자별 목표 가격·도착일 알림 규칙."""

    __tablename__ = "price_alert_rules"

    alert_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    buyer_id: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    product_key: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    title: Mapped[str] = mapped_column(String(512), nullable=False)
    target_krw: Mapped[int] = mapped_column(Integer, nullable=False)
    max_arrival_days: Mapped[int | None] = mapped_column(Integer, nullable=True)
    status: Mapped[str] = mapped_column(String(32), default="ACTIVE", nullable=False)  # ACTIVE | TRIGGERED | CANCELLED
    last_triggered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)


class ScheduledJobRecord(Base):
    """내구성 장기 워크플로(반복 구매 실행·가격 알림·통관 보완 리마인더) 영구 작업 큐."""

    __tablename__ = "scheduled_jobs"

    job_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    job_type: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    buyer_id: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    target_ref: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    run_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True, nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="PENDING", index=True, nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    max_attempts: Mapped[int] = mapped_column(Integer, default=3, nullable=False)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    payload_json: Mapped[str] = mapped_column(Text, default="{}", nullable=False)
    result_json: Mapped[str] = mapped_column(Text, default="{}", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow, nullable=False
    )


class KeyRotationAuditRecord(Base):
    """KMS 마스터 키(KEK) 회전 및 DEK 재래핑 이력."""

    __tablename__ = "key_rotation_audits"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    previous_key_id: Mapped[str] = mapped_column(String(64), nullable=False)
    new_key_id: Mapped[str] = mapped_column(String(64), nullable=False)
    rewrapped_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    operator: Mapped[str] = mapped_column(String(128), default="system", nullable=False)
    rotated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)


class CommerceDatabase:
    """SQLAlchemy 2.0 세션 팩토리 및 초기화 헬퍼."""

    def __init__(self, db_url: str | Path = ":memory:"):
        if isinstance(db_url, Path):
            db_url.parent.mkdir(parents=True, exist_ok=True)
            url = f"sqlite:///{db_url.as_posix()}"
        elif db_url == ":memory:":
            url = "sqlite:///:memory:"
        elif "://" in db_url:
            url = db_url
        else:
            path = Path(db_url)
            path.parent.mkdir(parents=True, exist_ok=True)
            url = f"sqlite:///{path.as_posix()}"

        self._is_sqlite_memory = url == "sqlite:///:memory:"
        self._lock = threading.RLock() if self._is_sqlite_memory else None

        if self._is_sqlite_memory:
            self.engine = create_engine(
                url,
                future=True,
                connect_args={"check_same_thread": False},
                poolclass=StaticPool,
            )
        elif url.startswith("sqlite:"):
            self.engine = create_engine(url, future=True, connect_args={"check_same_thread": False})
        else:
            self.engine = create_engine(url, future=True)

        if url.startswith("sqlite:"):
            is_file_sqlite = not self._is_sqlite_memory

            @event.listens_for(self.engine, "connect")
            def _set_sqlite_pragmas(dbapi_connection, _connection_record):
                cursor = dbapi_connection.cursor()
                cursor.execute("PRAGMA foreign_keys=ON")
                cursor.execute("PRAGMA busy_timeout=5000")
                if is_file_sqlite:
                    cursor.execute("PRAGMA journal_mode=WAL")
                cursor.close()

        Base.metadata.create_all(self.engine)
        self.SessionLocal = sessionmaker(bind=self.engine, expire_on_commit=False)

    @contextmanager
    def session(self):
        if self._lock is not None:
            with self._lock, self.SessionLocal() as sess:
                yield sess
        else:
            with self.SessionLocal() as sess:
                yield sess

    @property
    def dialect_name(self) -> str:
        return self.engine.dialect.name

    def close(self) -> None:
        self.engine.dispose()

    def __enter__(self) -> CommerceDatabase:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()
