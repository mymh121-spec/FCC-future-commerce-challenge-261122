"""일회성 구매 승인·멱등성 결제 실행·응답 유실 복구·웹훅 중복 차단·반복 구매·합배송 부분 환불 엔진.

README.md · architecture.md(4~5단계) · thinking.md(OWASP 거래 승인 지침)의 모든 불변 조건을 강제한다.
"""

from __future__ import annotations

import hashlib
import json
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

from pydantic import BaseModel, Field
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from fcc_commerce.pg_adapters import PaymentGateway, PgOutcome
from fcc_commerce.pii_guard import sanitize_payload_for_llm
from fcc_commerce.repository import (
    AffiliateLedgerRecord,
    ApprovalRecord,
    AuditLogRecord,
    CommerceDatabase,
    OrderRecord,
    PaymentAttemptRecord,
    RecurringPlanRecord,
    RefundRecord,
    ShipmentItemRecord,
    ShipmentRecord,
    WebhookEventRecord,
)

SENSITIVE_AUDIT_KEYS = frozenset({"token", "raw_token", "approval_token", "card_number", "cvv", "private_key", "pccc"})


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _ensure_aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def _scrub_audit_details(details: dict[str, Any]) -> str:
    cleaned = sanitize_payload_for_llm(
        {k: v for k, v in details.items() if k.lower() not in SENSITIVE_AUDIT_KEYS}
    )
    return json.dumps(cleaned, ensure_ascii=False, default=str)


class LiveQuoteCheck(BaseModel):
    """결제 직전 최신 재고·금액·쿠폰·기한·포인트 재검증 입력."""

    quote_version: int = 1
    current_amount_minor: int
    current_total_krw: int
    current_points_used_krw: int = 0
    currency: str = "KRW"
    in_stock: bool = True
    coupon_valid: bool = True
    shipping_verified: bool = True
    delivery_on_time: bool = True
    actual_point_balance: int | None = None


class ApprovalIssuance(BaseModel):
    approval_id: str
    order_id: str
    approval_version: int
    expires_at: datetime
    raw_token: str  # 호출자에게만 1회 반환, DB와 로그에는 절대 평문 미저장


class PaymentExecutionOutcome(BaseModel):
    order_id: str
    attempt_id: str | None = None
    idempotency_key: str | None = None
    status: str
    tx_id: str | None = None
    reapproval_required: bool = False
    prompt_korean: str | None = None
    auth_redirect_url: str | None = None
    message: str


class WebhookOutcome(BaseModel):
    accepted: bool
    duplicate: bool
    order_id: str
    order_status: str
    message: str


class RecurringCycleOutcome(BaseModel):
    plan_id: str
    cycle_number: int
    status: str  # EXECUTED | HELD_ONE_OFF | CANCELLED | EXPIRED | REAPPROVAL_REQUIRED | ALREADY_EXECUTED
    order_id: str | None = None
    tx_id: str | None = None
    prompt_korean: str | None = None
    message: str


class OrderDetailSummary(BaseModel):
    """디버깅·UI·API 공용 주문 전체 라이프사이클 스냅샷."""

    order_id: str
    buyer_id: str
    quote_id: str
    product_key: str
    title: str
    seller: str
    quantity: int
    currency: str
    amount_minor: int
    total_krw: int
    points_used_krw: int
    payment_route: str
    status: str
    refunded_amount_minor: int = 0
    remaining_refundable_minor: int = 0
    refunded_krw: int = 0
    remaining_refundable_krw: int = 0
    available_actions: list[str] = Field(default_factory=list)
    approvals: list[dict[str, Any]] = Field(default_factory=list)
    payment_attempts: list[dict[str, Any]] = Field(default_factory=list)
    refunds: list[dict[str, Any]] = Field(default_factory=list)
    affiliate_ledger: dict[str, Any] | None = None
    audit_logs: list[dict[str, Any]] = Field(default_factory=list)


class OrderWorkflowEngine:
    """트랜잭션 경계 안에서 승인·주문·결제·배송·환불·반복 구매 상태를 안전하게 전환한다."""

    def __init__(self, db: CommerceDatabase):
        self.db = db

    def _audit(
        self,
        session,
        *,
        buyer_id: str,
        action: str,
        summary: str,
        order_id: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        session.add(
            AuditLogRecord(
                buyer_id=buyer_id,
                order_id=order_id,
                action=action,
                summary=summary,
                details_json=_scrub_audit_details(details or {}),
            )
        )

    def create_order(
        self,
        *,
        buyer_id: str,
        quote_id: str,
        product_key: str,
        title: str,
        seller: str,
        amount_minor: int,
        total_krw: int,
        payment_route: str,
        currency: str = "KRW",
        quantity: int = 1,
        points_used_krw: int = 0,
        quote_version: int = 1,
        is_affiliated: bool = False,
        commission_bps: int = 0,
    ) -> OrderRecord:
        order = OrderRecord(
            order_id=f"ord_{uuid4().hex[:12]}",
            buyer_id=buyer_id,
            quote_id=quote_id,
            quote_version=quote_version,
            product_key=product_key,
            title=title,
            seller=seller,
            quantity=quantity,
            currency=currency.upper(),
            amount_minor=amount_minor,
            total_krw=total_krw,
            points_used_krw=points_used_krw,
            payment_route=payment_route,
            status="PENDING_APPROVAL",
            is_affiliated=is_affiliated,
            commission_bps=commission_bps,
        )
        with self.db.session() as session:
            session.add(order)
            self._audit(
                session,
                buyer_id=buyer_id,
                order_id=order.order_id,
                action="ORDER_CREATED",
                summary=f"주문 생성 ({title}, {total_krw:,}원)",
                details={"quote_id": quote_id, "quote_version": quote_version, "payment_route": payment_route},
            )
            session.commit()
            session.refresh(order)
            return order

    def get_order(self, buyer_id: str, order_id: str) -> OrderRecord:
        """소유자(buyer_id) 일치 검증을 강제한다."""
        with self.db.session() as session:
            order = session.get(OrderRecord, order_id)
            if order is None or order.buyer_id != buyer_id:
                raise PermissionError("해당 주문을 찾을 수 없거나 접근 권한이 없습니다.")
            return order

    def issue_one_time_approval(
        self,
        *,
        buyer_id: str,
        order_id: str,
        max_krw_limit: int,
        max_points_limit: int = 0,
        ttl_seconds: int = 300,
        now: datetime | None = None,
    ) -> ApprovalIssuance:
        """난수 토큰 발급 후 서버에는 SHA-256 해시만 저장하고 원문은 감사 로그에서도 제외한다."""
        ts = _ensure_aware(now or _utc_now())
        expires_at = ts + timedelta(seconds=ttl_seconds)
        raw_token = secrets.token_urlsafe(32)
        token_hash = _hash_token(raw_token)

        with self.db.session() as session:
            order = session.get(OrderRecord, order_id)
            if order is None or order.buyer_id != buyer_id:
                raise PermissionError("승인할 주문을 찾을 수 없거나 접근 권한이 없습니다.")
            if order.status not in ("PENDING_APPROVAL", "REAPPROVAL_REQUIRED", "PAYMENT_FAILED"):
                raise ValueError(f"현재 주문 상태({order.status})에서는 새 승인을 발급할 수 없습니다.")

            # 기존에 남아 있는 ACTIVE 승인은 새 버전 발급 시 자동 철회(단일 활성 승인 불변 조건 유지)
            session.execute(
                update(ApprovalRecord)
                .where(
                    ApprovalRecord.order_id == order_id,
                    ApprovalRecord.buyer_id == buyer_id,
                    ApprovalRecord.status == "ACTIVE",
                )
                .values(status="REVOKED", revoked_at=ts)
            )

            prev_count = session.scalars(select(ApprovalRecord).where(ApprovalRecord.order_id == order_id)).all()
            next_version = len(prev_count) + 1

            approval = ApprovalRecord(
                approval_id=f"apr_{uuid4().hex[:12]}",
                buyer_id=buyer_id,
                order_id=order_id,
                approval_version=next_version,
                quote_version=order.quote_version,
                payment_route=order.payment_route,
                currency=order.currency,
                max_krw_limit=max_krw_limit,
                max_points_limit=max_points_limit,
                token_hash=token_hash,
                max_uses=1,
                used_count=0,
                status="ACTIVE",
                expires_at=expires_at,
            )
            session.add(approval)
            order.status = "APPROVED_READY"
            # 원문 토큰은 절대 details에 넣지 않는다.
            self._audit(
                session,
                buyer_id=buyer_id,
                order_id=order_id,
                action="APPROVAL_ISSUED",
                summary=f"일회성 구매 승인 발급 (v{next_version}, 한도 {max_krw_limit:,}원)",
                details={
                    "approval_id": approval.approval_id,
                    "max_krw_limit": max_krw_limit,
                    "expires_at": expires_at.isoformat(),
                },
            )
            session.commit()
            return ApprovalIssuance(
                approval_id=approval.approval_id,
                order_id=order_id,
                approval_version=next_version,
                expires_at=expires_at,
                raw_token=raw_token,
            )

    def revoke_approval(self, *, buyer_id: str, approval_id: str, now: datetime | None = None) -> bool:
        ts = _ensure_aware(now or _utc_now())
        with self.db.session() as session:
            res = session.execute(
                update(ApprovalRecord)
                .where(
                    ApprovalRecord.approval_id == approval_id,
                    ApprovalRecord.buyer_id == buyer_id,
                    ApprovalRecord.status == "ACTIVE",
                )
                .values(status="REVOKED", revoked_at=ts)
            )
            if res.rowcount == 0:
                return False
            self._audit(
                session,
                buyer_id=buyer_id,
                action="APPROVAL_REVOKED",
                summary=f"일회성 구매 승인 철회 ({approval_id})",
                details={"approval_id": approval_id},
            )
            session.commit()
            return True

    def _record_affiliate_settlement(self, session, order: OrderRecord) -> None:
        if not order.is_affiliated or order.commission_bps <= 0:
            return
        existing = session.scalar(
            select(AffiliateLedgerRecord).where(AffiliateLedgerRecord.order_id == order.order_id)
        )
        if existing is not None:
            return
        comm = (order.total_krw * order.commission_bps) // 10_000
        session.add(
            AffiliateLedgerRecord(
                ledger_id=f"aff_{uuid4().hex[:12]}",
                order_id=order.order_id,
                seller=order.seller,
                gross_krw=order.total_krw,
                refunded_krw=0,
                commission_bps=order.commission_bps,
                net_commission_krw=comm,
                status="CONFIRMED",
            )
        )

    def execute_approved_payment(
        self,
        *,
        buyer_id: str,
        order_id: str,
        raw_token: str,
        live_quote: LiveQuoteCheck,
        pg: PaymentGateway,
        simulate_post_payment_order_failure: bool = False,
        now: datetime | None = None,
    ) -> PaymentExecutionOutcome:
        """일회성 승인 토큰을 원자적으로 소비하고 결제 시도·멱등성 키 저장 후 PG를 호출한다."""
        ts = _ensure_aware(now or _utc_now())
        token_hash = _hash_token(raw_token)

        # 1단계: 트랜잭션 내에서 승인 검증 + 최신 견적 재검증 + 원자적 토큰 소비 + 결제 시도 기록
        with self.db.session() as session:
            order = session.get(OrderRecord, order_id)
            if order is None or order.buyer_id != buyer_id:
                raise PermissionError("주문을 찾을 수 없거나 소유자가 일치하지 않습니다.")

            approval = session.scalar(select(ApprovalRecord).where(ApprovalRecord.token_hash == token_hash))
            if approval is None:
                raise PermissionError("유효하지 않은 승인 토큰입니다.")
            if approval.buyer_id != buyer_id or approval.order_id != order_id:
                raise PermissionError("다른 사용자 또는 다른 주문의 승인 토큰은 재사용할 수 없습니다.")
            if approval.status == "REVOKED":
                raise ValueError("철회된 구매 승인입니다.")
            if approval.status == "CONSUMED" or approval.used_count >= approval.max_uses:
                raise ValueError("이미 사용된 일회성 구매 승인입니다.")
            if _ensure_aware(approval.expires_at) <= ts:
                approval.status = "EXPIRED"
                session.commit()
                raise ValueError("만료된 구매 승인입니다.")

            # 결제 직전 최신 조건 재검증
            if not live_quote.in_stock:
                return PaymentExecutionOutcome(
                    order_id=order_id,
                    status="BLOCKED_OUT_OF_STOCK",
                    reapproval_required=True,
                    prompt_korean="결제 직전 재고가 소진되었습니다. 다른 후보를 선택하세요.",
                    message="최신 재고 확인 실패",
                )
            if not live_quote.shipping_verified:
                return PaymentExecutionOutcome(
                    order_id=order_id,
                    status="HOLD_SHIPPING_UNKNOWN",
                    reapproval_required=True,
                    prompt_korean="배송비가 미확인 상태로 바뀌어 총지출 상한을 확인할 때까지 결제를 보류했습니다.",
                    message="배송비 미확인으로 실행 보류",
                )
            if not live_quote.coupon_valid:
                order.status = "REAPPROVAL_REQUIRED"
                session.commit()
                return PaymentExecutionOutcome(
                    order_id=order_id,
                    status="COUPON_EXPIRED",
                    reapproval_required=True,
                    prompt_korean="적용 예정이던 쿠폰이 만료되었습니다. 다른 유효 결제 경로나 변경 조건을 확인하세요.",
                    message="쿠폰 만료로 실행 중단",
                )
            if not live_quote.delivery_on_time:
                order.status = "REAPPROVAL_REQUIRED"
                session.commit()
                return PaymentExecutionOutcome(
                    order_id=order_id,
                    status="DEADLINE_EXCEEDED",
                    reapproval_required=True,
                    prompt_korean="예상 도착일이 요청 기한을 넘깁니다. 기한을 조정할까요?",
                    message="배송 기한 초과",
                )
            if live_quote.currency.upper() != approval.currency.upper():
                order.status = "REAPPROVAL_REQUIRED"
                session.commit()
                return PaymentExecutionOutcome(
                    order_id=order_id,
                    status="CURRENCY_CHANGED",
                    reapproval_required=True,
                    prompt_korean="결제 통화가 변경되어 새 승인이 필요합니다.",
                    message="결제 통화 불일치",
                )
            if (
                live_quote.actual_point_balance is not None
                and live_quote.current_points_used_krw > live_quote.actual_point_balance
            ):
                order.status = "REAPPROVAL_REQUIRED"
                session.commit()
                return PaymentExecutionOutcome(
                    order_id=order_id,
                    status="INSUFFICIENT_POINTS",
                    reapproval_required=True,
                    prompt_korean="보유 포인트 잔액이 부족합니다. 잔액 기준 새 견적을 확인하세요.",
                    message="포인트 잔액 부족",
                )
            if live_quote.current_total_krw > approval.max_krw_limit:
                delta = live_quote.current_total_krw - approval.max_krw_limit
                order.status = "REAPPROVAL_REQUIRED"
                session.commit()
                return PaymentExecutionOutcome(
                    order_id=order_id,
                    status="PRICE_DRIFT_EXCEEDED",
                    reapproval_required=True,
                    prompt_korean=(
                        f"가격이 승인 한도를 {delta:,}원 초과했습니다 "
                        f"({approval.max_krw_limit:,}원 → {live_quote.current_total_krw:,}원). 한도를 올릴까요?"
                    ),
                    message="승인 후 가격 상승으로 실행 차단",
                )
            if live_quote.current_points_used_krw > approval.max_points_limit:
                order.status = "REAPPROVAL_REQUIRED"
                session.commit()
                return PaymentExecutionOutcome(
                    order_id=order_id,
                    status="POINT_LIMIT_EXCEEDED",
                    reapproval_required=True,
                    prompt_korean="사용 포인트가 승인 한도를 초과했습니다. 새 승인이 필요합니다.",
                    message="포인트 승인 한도 초과",
                )

            # 원자적 1회 소비 (동시 실행 경합 차단)
            consumed = session.execute(
                update(ApprovalRecord)
                .where(
                    ApprovalRecord.approval_id == approval.approval_id,
                    ApprovalRecord.status == "ACTIVE",
                    ApprovalRecord.used_count < ApprovalRecord.max_uses,
                )
                .values(used_count=ApprovalRecord.used_count + 1, status="CONSUMED")
            )
            if consumed.rowcount != 1:
                raise ValueError("동시 결제 시도 또는 이미 소비된 승인입니다.")

            attempt_id = f"att_{uuid4().hex[:12]}"
            idempotency_key = f"idem:{order.order_id}:v{approval.approval_version}"
            attempt = PaymentAttemptRecord(
                attempt_id=attempt_id,
                order_id=order.order_id,
                buyer_id=buyer_id,
                approval_id=approval.approval_id,
                idempotency_key=idempotency_key,
                provider=pg.provider_name,
                amount_minor=live_quote.current_amount_minor,
                currency=live_quote.currency.upper(),
                status="INITIATED",
            )
            session.add(attempt)
            order.amount_minor = live_quote.current_amount_minor
            order.total_krw = live_quote.current_total_krw
            order.points_used_krw = live_quote.current_points_used_krw
            order.status = "PAYMENT_IN_PROGRESS"
            self._audit(
                session,
                buyer_id=buyer_id,
                order_id=order_id,
                action="PAYMENT_ATTEMPT_CREATED",
                summary=f"결제 시도 저장 ({idempotency_key})",
                details={"attempt_id": attempt_id, "idempotency_key": idempotency_key},
            )
            session.commit()

        # 2단계: DB 트랜잭션 밖에서 PG 호출 (동일 멱등성 키 사용)
        pg_reply = pg.charge(
            attempt_id=attempt_id,
            idempotency_key=idempotency_key,
            amount_minor=live_quote.current_amount_minor,
            currency=live_quote.currency.upper(),
            payment_method=order.payment_route,
            order_id=order_id,
        )

        # 3단계: 결과 반영 (응답 지연 / 추가 인증 / 결제 후 주문 생성 실패 복구 포함)
        with self.db.session() as session:
            db_order = session.get(OrderRecord, order_id)
            db_attempt = session.get(PaymentAttemptRecord, attempt_id)
            assert db_order is not None and db_attempt is not None

            if pg_reply.outcome == PgOutcome.APPROVED:
                if simulate_post_payment_order_failure and pg_reply.tx_id:
                    # 결제 성공 후 가맹점 주문 생성 실패 -> 즉시 자동 취소/환불 요청
                    rf = pg.refund(
                        tx_id=pg_reply.tx_id,
                        amount_minor=live_quote.current_amount_minor,
                        currency=live_quote.currency.upper(),
                        reason="결제 후 주문 생성 실패 자동 복구 취소",
                    )
                    db_attempt.tx_id = pg_reply.tx_id
                    db_attempt.status = "REFUNDED" if rf.succeeded else "RECOVERY_REQUIRED"
                    db_order.status = "CANCELLED_REFUNDED" if rf.succeeded else "RECOVERY_REQUIRED"
                    session.add(
                        RefundRecord(
                            refund_id=f"ref_{uuid4().hex[:10]}",
                            order_id=order_id,
                            buyer_id=buyer_id,
                            tx_id=pg_reply.tx_id,
                            amount_minor=live_quote.current_amount_minor,
                            currency=live_quote.currency.upper(),
                            reason="결제 후 주문 생성 실패 자동 취소",
                            is_partial=False,
                            status="COMPLETED" if rf.succeeded else "FAILED",
                            completed_at=_utc_now() if rf.succeeded else None,
                        )
                    )
                    self._audit(
                        session,
                        buyer_id=buyer_id,
                        order_id=order_id,
                        action="ORDER_CREATION_FAILURE_RECOVERED",
                        summary="결제 후 주문 생성 실패로 자동 취소·환불 처리",
                        details={"tx_id": pg_reply.tx_id, "refund_tx_id": rf.refund_tx_id},
                    )
                    session.commit()
                    return PaymentExecutionOutcome(
                        order_id=order_id,
                        attempt_id=attempt_id,
                        idempotency_key=idempotency_key,
                        status=db_order.status,
                        tx_id=pg_reply.tx_id,
                        message="결제 후 주문 생성에 실패해 기존 거래를 자동 취소·환불했습니다.",
                    )

                db_attempt.tx_id = pg_reply.tx_id
                db_attempt.status = "CONFIRMED"
                db_order.status = "CONFIRMED"
                self._record_affiliate_settlement(session, db_order)
                self._audit(
                    session,
                    buyer_id=buyer_id,
                    order_id=order_id,
                    action="ORDER_CONFIRMED",
                    summary=f"결제 승인 및 주문 확정 ({pg_reply.tx_id})",
                    details={"tx_id": pg_reply.tx_id},
                )
                session.commit()
                return PaymentExecutionOutcome(
                    order_id=order_id,
                    attempt_id=attempt_id,
                    idempotency_key=idempotency_key,
                    status="CONFIRMED",
                    tx_id=pg_reply.tx_id,
                    message="결제가 승인되어 주문이 확정되었습니다.",
                )

            if pg_reply.outcome == PgOutcome.TIMEOUT:
                if pg_reply.tx_id:
                    db_attempt.tx_id = pg_reply.tx_id
                db_attempt.status = "RESULT_PENDING"
                db_attempt.error_message = pg_reply.message
                db_order.status = "RESULT_PENDING"
                self._audit(
                    session,
                    buyer_id=buyer_id,
                    order_id=order_id,
                    action="PAYMENT_RESULT_PENDING",
                    summary="PG/온체인 응답 지연 — 결과 확인 중 전환",
                    details={"idempotency_key": idempotency_key, "tx_id": pg_reply.tx_id},
                )
                session.commit()
                return PaymentExecutionOutcome(
                    order_id=order_id,
                    attempt_id=attempt_id,
                    idempotency_key=idempotency_key,
                    status="RESULT_PENDING",
                    tx_id=pg_reply.tx_id,
                    message=pg_reply.message
                    or "결제 응답이 지연되어 '결과 확인 중'으로 전환했습니다. 거래 조회 후 처리합니다.",
                )

            if pg_reply.outcome == PgOutcome.ADDITIONAL_AUTH_REQUIRED:
                db_attempt.tx_id = pg_reply.tx_id
                db_attempt.status = "ADDITIONAL_AUTH_REQUIRED"
                db_order.status = "ADDITIONAL_AUTH_REQUIRED"
                session.commit()
                return PaymentExecutionOutcome(
                    order_id=order_id,
                    attempt_id=attempt_id,
                    idempotency_key=idempotency_key,
                    status="ADDITIONAL_AUTH_REQUIRED",
                    tx_id=pg_reply.tx_id,
                    auth_redirect_url=pg_reply.auth_redirect_url,
                    message="추가 본인 인증(OTP/3DS)을 완료해 주세요.",
                )

            if pg_reply.tx_id:
                db_attempt.tx_id = pg_reply.tx_id
            db_attempt.status = "FAILED"
            db_attempt.error_message = pg_reply.message
            db_order.status = "PAYMENT_FAILED"
            session.commit()
            return PaymentExecutionOutcome(
                order_id=order_id,
                attempt_id=attempt_id,
                idempotency_key=idempotency_key,
                status="PAYMENT_FAILED",
                tx_id=pg_reply.tx_id,
                message=f"결제 거절: {pg_reply.message}",
            )

    def reconcile_pending_payment(
        self,
        *,
        buyer_id: str,
        attempt_id: str,
        pg: PaymentGateway,
    ) -> PaymentExecutionOutcome:
        """응답 지연('결과 확인 중') 거래를 PG에서 조회해 중복 청구 없이 최종 상태를 확정한다."""
        with self.db.session() as session:
            attempt = session.get(PaymentAttemptRecord, attempt_id)
            if attempt is None or attempt.buyer_id != buyer_id:
                raise PermissionError("결제 시도를 찾을 수 없거나 권한이 없습니다.")
            if attempt.status == "CONFIRMED":
                return PaymentExecutionOutcome(
                    order_id=attempt.order_id,
                    attempt_id=attempt_id,
                    idempotency_key=attempt.idempotency_key,
                    status="CONFIRMED",
                    tx_id=attempt.tx_id,
                    message="이미 확정된 거래입니다.",
                )
            idem_key = attempt.idempotency_key
            existing_tx = attempt.tx_id
            order_id = attempt.order_id

        queried = pg.query_transaction(idempotency_key=idem_key, tx_id=existing_tx)
        with self.db.session() as session:
            attempt = session.get(PaymentAttemptRecord, attempt_id)
            order = session.get(OrderRecord, order_id)
            assert attempt is not None and order is not None
            if queried.outcome == PgOutcome.APPROVED:
                if order.status != "CONFIRMED":
                    attempt.tx_id = queried.tx_id
                    attempt.status = "CONFIRMED"
                    order.status = "CONFIRMED"
                    self._record_affiliate_settlement(session, order)
                    self._audit(
                        session,
                        buyer_id=buyer_id,
                        order_id=order_id,
                        action="PAYMENT_RECONCILED_CONFIRMED",
                        summary=f"지연 거래 대조로 주문 1회 확정 ({queried.tx_id})",
                        details={"attempt_id": attempt_id, "tx_id": queried.tx_id},
                    )
                    session.commit()
                return PaymentExecutionOutcome(
                    order_id=order_id,
                    attempt_id=attempt_id,
                    idempotency_key=idem_key,
                    status="CONFIRMED",
                    tx_id=queried.tx_id,
                    message="기존 PG 거래 승인 확인으로 주문을 한 번만 확정했습니다.",
                )
            if queried.outcome == PgOutcome.DECLINED:
                attempt.status = "FAILED"
                order.status = "PAYMENT_FAILED"
                session.commit()
                return PaymentExecutionOutcome(
                    order_id=order_id,
                    attempt_id=attempt_id,
                    idempotency_key=idem_key,
                    status="PAYMENT_FAILED",
                    message="PG 거래가 거절된 것으로 확인되었습니다.",
                )
            return PaymentExecutionOutcome(
                order_id=order_id,
                attempt_id=attempt_id,
                idempotency_key=idem_key,
                status="RESULT_PENDING",
                tx_id=queried.tx_id or existing_tx,
                message=queried.message or "PG에 거래가 아직 접수되지 않았거나 처리 중입니다.",
            )

    def process_payment_webhook(
        self,
        *,
        provider: str,
        event_id: str,
        order_id: str,
        tx_id: str,
        event_type: str,
        payload: dict[str, Any] | None = None,
    ) -> WebhookOutcome:
        """결제 알림을 (provider, event_id) 유일성 제약으로 중복 제거해 1회만 반영한다."""
        with self.db.session() as session:
            order = session.get(OrderRecord, order_id)
            if order is None:
                raise ValueError(f"알 수 없는 주문 ID: {order_id}")

            session.add(
                WebhookEventRecord(
                    provider=provider,
                    event_id=event_id,
                    order_id=order_id,
                    tx_id=tx_id,
                    event_type=event_type,
                    payload_json=json.dumps(payload or {}, ensure_ascii=False),
                )
            )
            try:
                session.flush()
            except IntegrityError:
                session.rollback()
                current = session.get(OrderRecord, order_id)
                return WebhookOutcome(
                    accepted=True,
                    duplicate=True,
                    order_id=order_id,
                    order_status=current.status if current else "UNKNOWN",
                    message=f"중복 알림({event_id})을 걸러냈습니다.",
                )

            if event_type == "PAYMENT_SUCCEEDED":
                if order.status != "CONFIRMED":
                    order.status = "CONFIRMED"
                    attempt = session.scalar(
                        select(PaymentAttemptRecord)
                        .where(PaymentAttemptRecord.order_id == order_id)
                        .order_by(PaymentAttemptRecord.created_at.desc())
                    )
                    if attempt is not None:
                        attempt.tx_id = tx_id
                        attempt.status = "CONFIRMED"
                    self._record_affiliate_settlement(session, order)
                    self._audit(
                        session,
                        buyer_id=order.buyer_id,
                        order_id=order_id,
                        action="WEBHOOK_ORDER_CONFIRMED",
                        summary=f"웹훅({event_id})으로 주문 확정",
                        details={"provider": provider, "event_id": event_id, "tx_id": tx_id},
                    )
            elif event_type == "PAYMENT_FAILED" and order.status == "RESULT_PENDING":
                order.status = "PAYMENT_FAILED"
            session.commit()
            return WebhookOutcome(
                accepted=True,
                duplicate=False,
                order_id=order_id,
                order_status=order.status,
                message="웹훅 이벤트를 반영했습니다.",
            )

    def create_consolidated_shipment(
        self,
        *,
        buyer_id: str,
        order_ids: list[str],
        forwarder_id: str,
    ) -> ShipmentRecord:
        """여러 주문을 하나의 합배송 화물로 연결한다 (architecture.md 3단계)."""
        with self.db.session() as session:
            shipment = ShipmentRecord(
                shipment_id=f"shp_{uuid4().hex[:10]}",
                buyer_id=buyer_id,
                route_type="forwarder_consolidated",
                forwarder_id=forwarder_id,
                status="CONSOLIDATED_READY",
            )
            session.add(shipment)
            for oid in order_ids:
                order = session.get(OrderRecord, oid)
                if order is None or order.buyer_id != buyer_id:
                    raise PermissionError(f"주문 {oid}에 접근할 수 없습니다.")
                session.add(ShipmentItemRecord(shipment_id=shipment.shipment_id, order_id=oid, quantity=order.quantity))
            session.commit()
            session.refresh(shipment)
            return shipment

    def cancel_order(
        self,
        *,
        buyer_id: str,
        order_id: str,
        reason: str = "사용자 요청 취소",
        now: datetime | None = None,
    ) -> OrderRecord:
        """결제 확정 전 주문을 취소하고 남아 있는 활성 승인을 모두 철회한다."""
        ts = _ensure_aware(now or _utc_now())
        cancellable = {
            "PENDING_APPROVAL",
            "APPROVED_READY",
            "REAPPROVAL_REQUIRED",
            "PAYMENT_FAILED",
            "ADDITIONAL_AUTH_REQUIRED",
        }
        with self.db.session() as session:
            order = session.get(OrderRecord, order_id)
            if order is None or order.buyer_id != buyer_id:
                raise PermissionError("취소할 주문을 찾을 수 없거나 권한이 없습니다.")
            if order.status == "CANCELLED":
                return order
            if order.status not in cancellable:
                raise ValueError(
                    f"현재 상태({order.status})의 주문은 결제 전 취소가 불가합니다. "
                    "확정된 주문은 환불(request_refund)을 이용하세요."
                )

            revoked_res = session.execute(
                update(ApprovalRecord)
                .where(
                    ApprovalRecord.order_id == order_id,
                    ApprovalRecord.buyer_id == buyer_id,
                    ApprovalRecord.status == "ACTIVE",
                )
                .values(status="REVOKED", revoked_at=ts)
            )
            prev_status = order.status
            order.status = "CANCELLED"
            self._audit(
                session,
                buyer_id=buyer_id,
                order_id=order_id,
                action="ORDER_CANCELLED",
                summary=f"결제 전 주문 취소 ({prev_status} → CANCELLED, 사유: {reason})",
                details={"reason": reason, "revoked_approvals": revoked_res.rowcount},
            )
            session.commit()
            session.refresh(order)
            return order

    def complete_additional_auth(
        self,
        *,
        buyer_id: str,
        order_id: str,
        attempt_id: str,
        pg: PaymentGateway,
        approve: bool = True,
    ) -> PaymentExecutionOutcome:
        """ADDITIONAL_AUTH_REQUIRED(3DS/OTP) 대기 거래를 완료(승인 또는 실패) 처리한다."""
        with self.db.session() as session:
            order = session.get(OrderRecord, order_id)
            if order is None or order.buyer_id != buyer_id:
                raise PermissionError("주문을 찾을 수 없거나 권한이 없습니다.")
            if order.status != "ADDITIONAL_AUTH_REQUIRED":
                raise ValueError(f"추가 인증 대기 상태가 아닙니다 (현재 상태: {order.status}).")
            attempt = session.get(PaymentAttemptRecord, attempt_id)
            if attempt is None or attempt.order_id != order_id or attempt.buyer_id != buyer_id:
                raise PermissionError("해당 주문의 결제 시도를 찾을 수 없습니다.")
            if not attempt.tx_id:
                raise ValueError("추가 인증 대상 거래 ID가 없습니다.")
            auth_tx_id = attempt.tx_id
            idem_key = attempt.idempotency_key

        if hasattr(pg, "complete_auth"):
            reply = pg.complete_auth(tx_id=auth_tx_id, approve=approve)
        else:
            reply = pg.query_transaction(idempotency_key=idem_key, tx_id=auth_tx_id)

        with self.db.session() as session:
            db_order = session.get(OrderRecord, order_id)
            db_attempt = session.get(PaymentAttemptRecord, attempt_id)
            assert db_order is not None and db_attempt is not None

            if reply.outcome == PgOutcome.APPROVED:
                db_attempt.tx_id = reply.tx_id
                db_attempt.status = "CONFIRMED"
                db_order.status = "CONFIRMED"
                self._record_affiliate_settlement(session, db_order)
                self._audit(
                    session,
                    buyer_id=buyer_id,
                    order_id=order_id,
                    action="ADDITIONAL_AUTH_COMPLETED",
                    summary=f"추가 본인 인증(3DS/OTP) 승인 및 주문 확정 ({reply.tx_id})",
                    details={"attempt_id": attempt_id, "tx_id": reply.tx_id},
                )
                session.commit()
                return PaymentExecutionOutcome(
                    order_id=order_id,
                    attempt_id=attempt_id,
                    idempotency_key=idem_key,
                    status="CONFIRMED",
                    tx_id=reply.tx_id,
                    message="추가 본인 인증이 완료되어 주문이 확정되었습니다.",
                )

            db_attempt.status = "FAILED"
            db_attempt.error_message = reply.message
            db_order.status = "PAYMENT_FAILED"
            self._audit(
                session,
                buyer_id=buyer_id,
                order_id=order_id,
                action="ADDITIONAL_AUTH_DECLINED",
                summary=f"추가 본인 인증 거절/취소 ({reply.message})",
                details={"attempt_id": attempt_id},
            )
            session.commit()
            return PaymentExecutionOutcome(
                order_id=order_id,
                attempt_id=attempt_id,
                idempotency_key=idem_key,
                status="PAYMENT_FAILED",
                tx_id=reply.tx_id,
                message=f"추가 인증 실패: {reply.message}",
            )

    def request_refund(
        self,
        *,
        buyer_id: str,
        order_id: str,
        amount_minor: int,
        reason: str,
        pg: PaymentGateway,
        shipment_item_id: int | None = None,
        idempotency_key: str | None = None,
    ) -> RefundRecord:
        """전체 또는 합배송 내 단일 품목 부분 환불을 원거래 및 제휴 정산 원장에 연결한다."""
        deterministic_ref_id = (
            f"ref_{hashlib.sha256(f'{order_id}:{idempotency_key}'.encode()).hexdigest()[:12]}"
            if idempotency_key
            else f"ref_{uuid4().hex[:12]}"
        )
        with self.db.session() as session:
            if idempotency_key:
                existing_ref = session.get(RefundRecord, deterministic_ref_id)
                if existing_ref is not None and existing_ref.buyer_id == buyer_id:
                    return existing_ref

            order = session.get(OrderRecord, order_id)
            if order is None or order.buyer_id != buyer_id:
                raise PermissionError("환불할 주문을 찾을 수 없거나 권한이 없습니다.")
            if order.status not in ("CONFIRMED", "PARTIALLY_REFUNDED"):
                raise ValueError(f"현재 상태({order.status})에서는 환불할 수 없습니다.")
            attempt = session.scalar(
                select(PaymentAttemptRecord).where(
                    PaymentAttemptRecord.order_id == order_id,
                    PaymentAttemptRecord.status == "CONFIRMED",
                )
            )
            if attempt is None or not attempt.tx_id:
                raise ValueError("원거래 승인 기록을 찾을 수 없습니다.")

            # 완료(COMPLETED)된 환불만 합산한다 (실패한 환불 시도는 잔여 환불 한도를 차감하지 않음).
            already_refunded = sum(
                r.amount_minor
                for r in session.scalars(
                    select(RefundRecord).where(
                        RefundRecord.order_id == order_id,
                        RefundRecord.status == "COMPLETED",
                    )
                ).all()
            )
            remaining = order.amount_minor - already_refunded
            if amount_minor <= 0 or amount_minor > remaining:
                raise ValueError(
                    f"환불 요청 금액({amount_minor})이 잔여 결제액({remaining} {order.currency})을 초과합니다."
                )

            pg_rf = pg.refund(tx_id=attempt.tx_id, amount_minor=amount_minor, currency=order.currency, reason=reason)
            is_partial = (already_refunded + amount_minor) < order.amount_minor
            refund = RefundRecord(
                refund_id=deterministic_ref_id,
                order_id=order_id,
                buyer_id=buyer_id,
                tx_id=attempt.tx_id,
                amount_minor=amount_minor,
                currency=order.currency,
                reason=reason,
                is_partial=is_partial,
                shipment_item_id=shipment_item_id,
                status="COMPLETED" if pg_rf.succeeded else "FAILED",
                completed_at=_utc_now() if pg_rf.succeeded else None,
            )
            session.add(refund)
            if pg_rf.succeeded:
                order.status = "PARTIALLY_REFUNDED" if is_partial else "REFUNDED"
                if shipment_item_id is not None:
                    item = session.get(ShipmentItemRecord, shipment_item_id)
                    if item and item.order_id == order_id:
                        item.status = "REFUNDED"
                # 합배송된 다른 주문은 영향 없이 유지된다!
                ledger = session.scalar(
                    select(AffiliateLedgerRecord).where(AffiliateLedgerRecord.order_id == order_id)
                )
                if ledger is not None:
                    # 원화 기준 비례 차감
                    ratio = (already_refunded + amount_minor) / max(1, order.amount_minor)
                    ledger.refunded_krw = int(round(ledger.gross_krw * ratio))
                    net_gross = max(0, ledger.gross_krw - ledger.refunded_krw)
                    ledger.net_commission_krw = (net_gross * ledger.commission_bps) // 10_000
                    ledger.status = "PARTIALLY_ADJUSTED" if is_partial else "CANCELLED"
            self._audit(
                session,
                buyer_id=buyer_id,
                order_id=order_id,
                action="REFUND_PROCESSED" if pg_rf.succeeded else "REFUND_FAILED",
                summary=(
                    f"{'부분' if is_partial else '전체'} 환불 완료 ({amount_minor} {order.currency})"
                    if pg_rf.succeeded
                    else f"환불 실패 ({amount_minor} {order.currency}): {pg_rf.message}"
                ),
                details={
                    "refund_id": refund.refund_id,
                    "reason": reason,
                    "is_partial": is_partial,
                    "succeeded": pg_rf.succeeded,
                },
            )
            session.commit()
            session.refresh(refund)
            return refund

    def list_orders(
        self,
        buyer_id: str,
        *,
        status: str | None = None,
        limit: int = 50,
    ) -> list[OrderDetailSummary]:
        """구매자 소유 주문 목록을 잔여 환불액 및 가능한 다음 액션과 함께 조회한다."""
        with self.db.session() as session:
            stmt = select(OrderRecord).where(OrderRecord.buyer_id == buyer_id)
            if status:
                stmt = stmt.where(OrderRecord.status == status)
            orders = list(session.scalars(stmt.order_by(OrderRecord.created_at.desc()).limit(limit)).all())
        return [self.get_order_detail(buyer_id, o.order_id) for o in orders]

    def get_order_detail(self, buyer_id: str, order_id: str) -> OrderDetailSummary:
        """주문 1건의 승인·결제시도·환불·잔여환불액·정산원장·감사로그를 통합 조회한다."""
        with self.db.session() as session:
            order = session.get(OrderRecord, order_id)
            if order is None or order.buyer_id != buyer_id:
                raise PermissionError("해당 주문을 찾을 수 없거나 접근 권한이 없습니다.")

            approvals = list(
                session.scalars(
                    select(ApprovalRecord)
                    .where(ApprovalRecord.order_id == order_id)
                    .order_by(ApprovalRecord.approval_version.asc())
                ).all()
            )
            attempts = list(
                session.scalars(
                    select(PaymentAttemptRecord)
                    .where(PaymentAttemptRecord.order_id == order_id)
                    .order_by(PaymentAttemptRecord.created_at.asc())
                ).all()
            )
            refunds = list(
                session.scalars(
                    select(RefundRecord)
                    .where(RefundRecord.order_id == order_id)
                    .order_by(RefundRecord.requested_at.asc())
                ).all()
            )
            ledger = session.scalar(
                select(AffiliateLedgerRecord).where(AffiliateLedgerRecord.order_id == order_id)
            )
            logs = list(
                session.scalars(
                    select(AuditLogRecord)
                    .where(AuditLogRecord.buyer_id == buyer_id, AuditLogRecord.order_id == order_id)
                    .order_by(AuditLogRecord.id.asc())
                ).all()
            )

            refunded_minor = sum(r.amount_minor for r in refunds if r.status == "COMPLETED")
            remaining_minor = max(0, order.amount_minor - refunded_minor)
            ratio = refunded_minor / max(1, order.amount_minor)
            refunded_krw = int(round(order.total_krw * ratio))
            remaining_krw = max(0, order.total_krw - refunded_krw)

            actions: list[str] = []
            if order.status in ("PENDING_APPROVAL", "REAPPROVAL_REQUIRED", "PAYMENT_FAILED"):
                actions.extend(["issue_approval", "cancel"])
            elif order.status == "APPROVED_READY":
                actions.extend(["execute_payment", "revoke_approval", "cancel"])
            elif order.status == "RESULT_PENDING":
                actions.extend(["reconcile", "webhook"])
            elif order.status == "ADDITIONAL_AUTH_REQUIRED":
                actions.extend(["complete_auth", "cancel"])
            elif order.status in ("CONFIRMED", "PARTIALLY_REFUNDED") and remaining_minor > 0:
                actions.append("refund")

            return OrderDetailSummary(
                order_id=order.order_id,
                buyer_id=order.buyer_id,
                quote_id=order.quote_id,
                product_key=order.product_key,
                title=order.title,
                seller=order.seller,
                quantity=order.quantity,
                currency=order.currency,
                amount_minor=order.amount_minor,
                total_krw=order.total_krw,
                points_used_krw=order.points_used_krw,
                payment_route=order.payment_route,
                status=order.status,
                refunded_amount_minor=refunded_minor,
                remaining_refundable_minor=remaining_minor,
                refunded_krw=refunded_krw,
                remaining_refundable_krw=remaining_krw,
                available_actions=actions,
                approvals=[
                    {
                        "approval_id": a.approval_id,
                        "version": a.approval_version,
                        "status": a.status,
                        "max_krw_limit": a.max_krw_limit,
                        "max_points_limit": a.max_points_limit,
                        "used_count": a.used_count,
                        "expires_at": a.expires_at.isoformat(),
                    }
                    for a in approvals
                ],
                payment_attempts=[
                    {
                        "attempt_id": p.attempt_id,
                        "idempotency_key": p.idempotency_key,
                        "provider": p.provider,
                        "amount_minor": p.amount_minor,
                        "currency": p.currency,
                        "tx_id": p.tx_id,
                        "status": p.status,
                        "error_message": p.error_message,
                    }
                    for p in attempts
                ],
                refunds=[
                    {
                        "refund_id": r.refund_id,
                        "tx_id": r.tx_id,
                        "amount_minor": r.amount_minor,
                        "currency": r.currency,
                        "reason": r.reason,
                        "is_partial": r.is_partial,
                        "status": r.status,
                        "completed_at": r.completed_at.isoformat() if r.completed_at else None,
                    }
                    for r in refunds
                ],
                affiliate_ledger=(
                    {
                        "ledger_id": ledger.ledger_id,
                        "gross_krw": ledger.gross_krw,
                        "refunded_krw": ledger.refunded_krw,
                        "commission_bps": ledger.commission_bps,
                        "net_commission_krw": ledger.net_commission_krw,
                        "status": ledger.status,
                    }
                    if ledger is not None
                    else None
                ),
                audit_logs=[
                    {
                        "id": log.id,
                        "action": log.action,
                        "summary": log.summary,
                        "details": json.loads(log.details_json or "{}"),
                        "created_at": log.created_at.isoformat(),
                    }
                    for log in logs
                ],
            )

    # ---- Phase 5: 반복 구매 (승인 버전 조건부 갱신 & 일회성 보류) ----

    def create_recurring_plan(
        self,
        *,
        buyer_id: str,
        product_key: str,
        title: str,
        seller: str,
        max_krw_per_cycle: int,
        interval_days: int = 30,
        max_points_per_cycle: int = 0,
        expires_at: datetime | None = None,
    ) -> RecurringPlanRecord:
        plan = RecurringPlanRecord(
            plan_id=f"rec_{uuid4().hex[:12]}",
            buyer_id=buyer_id,
            product_key=product_key,
            title=title,
            seller=seller,
            interval_days=interval_days,
            max_krw_per_cycle=max_krw_per_cycle,
            max_points_per_cycle=max_points_per_cycle,
            approval_version=1,
            status="ACTIVE",
            next_cycle_number=1,
            expires_at=expires_at,
        )
        with self.db.session() as session:
            session.add(plan)
            self._audit(
                session,
                buyer_id=buyer_id,
                action="RECURRING_PLAN_CREATED",
                summary=f"반복 구매 등록 ({title}, 회차 한도 {max_krw_per_cycle:,}원)",
                details={"plan_id": plan.plan_id, "interval_days": interval_days},
            )
            session.commit()
            session.refresh(plan)
            return plan

    def hold_current_recurring_cycle(self, *, buyer_id: str, plan_id: str) -> RecurringPlanRecord:
        """'이번에는 다른 걸로' 요청 시 해당 회차 자동 실행만 보류한다."""
        with self.db.session() as session:
            plan = session.get(RecurringPlanRecord, plan_id)
            if plan is None or plan.buyer_id != buyer_id:
                raise PermissionError("반복 구매 설정을 찾을 수 없거나 권한이 없습니다.")
            plan.one_off_hold_cycle = plan.next_cycle_number
            self._audit(
                session,
                buyer_id=buyer_id,
                action="RECURRING_CYCLE_HELD",
                summary=f"반복 구매 {plan.next_cycle_number}회차 일회성 보류",
                details={"plan_id": plan_id, "cycle": plan.next_cycle_number},
            )
            session.commit()
            session.refresh(plan)
            return plan

    def cancel_recurring_plan(self, *, buyer_id: str, plan_id: str, expected_version: int) -> bool:
        """반복 구매 해제와 결제 시작의 순서를 승인 버전 조건부 갱신으로 직렬화한다."""
        with self.db.session() as session:
            res = session.execute(
                update(RecurringPlanRecord)
                .where(
                    RecurringPlanRecord.plan_id == plan_id,
                    RecurringPlanRecord.buyer_id == buyer_id,
                    RecurringPlanRecord.approval_version == expected_version,
                    RecurringPlanRecord.status == "ACTIVE",
                )
                .values(status="CANCELLED", approval_version=expected_version + 1)
            )
            if res.rowcount != 1:
                return False
            self._audit(
                session,
                buyer_id=buyer_id,
                action="RECURRING_PLAN_CANCELLED",
                summary=f"반복 구매 승인 해제 ({plan_id}, v{expected_version} -> v{expected_version + 1})",
                details={"plan_id": plan_id},
            )
            session.commit()
            return True

    def execute_recurring_cycle(
        self,
        *,
        buyer_id: str,
        plan_id: str,
        expected_version: int,
        live_quote: LiveQuoteCheck,
        pg: PaymentGateway,
        now: datetime | None = None,
    ) -> RecurringCycleOutcome:
        """반복 구매 회차를 1회만 확보해 실행한다. 해제·만료·일회성 보류·가격 변경 시 결제를 중단한다."""
        ts = _ensure_aware(now or _utc_now())
        with self.db.session() as session:
            plan = session.get(RecurringPlanRecord, plan_id)
            if plan is None or plan.buyer_id != buyer_id:
                raise PermissionError("반복 구매 설정을 찾을 수 없거나 권한이 없습니다.")

            cycle = plan.next_cycle_number
            if plan.status != "ACTIVE" or plan.approval_version != expected_version:
                return RecurringCycleOutcome(
                    plan_id=plan_id,
                    cycle_number=cycle,
                    status="CANCELLED",
                    message="반복 구매 승인이 해제되었거나 버전이 변경되어 실행을 중단했습니다.",
                )
            if plan.expires_at is not None and _ensure_aware(plan.expires_at) <= ts:
                plan.status = "EXPIRED"
                session.commit()
                return RecurringCycleOutcome(
                    plan_id=plan_id,
                    cycle_number=cycle,
                    status="EXPIRED",
                    prompt_korean="반복 구매 위임 기간이 만료되었습니다. 계속 이용하려면 다시 승인해 주세요.",
                    message="반복 구매 만료",
                )
            if plan.one_off_hold_cycle == cycle:
                return RecurringCycleOutcome(
                    plan_id=plan_id,
                    cycle_number=cycle,
                    status="HELD_ONE_OFF",
                    prompt_korean=(
                        f"{cycle}회차는 '이번에는 다른 걸로' 요청에 따라 자동 실행을 보류했습니다. "
                        "대체 후보를 선택하세요."
                    ),
                    message="일회성 변경으로 해당 회차 자동 실행 보류",
                )
            if not live_quote.in_stock or not live_quote.delivery_on_time:
                return RecurringCycleOutcome(
                    plan_id=plan_id,
                    cycle_number=cycle,
                    status="REAPPROVAL_REQUIRED",
                    prompt_korean="재고 또는 배송 조건이 변경되어 이번 회차 확인이 필요합니다.",
                    message="재고/배송 조건 불충족",
                )
            if live_quote.current_total_krw > plan.max_krw_per_cycle:
                delta = live_quote.current_total_krw - plan.max_krw_per_cycle
                return RecurringCycleOutcome(
                    plan_id=plan_id,
                    cycle_number=cycle,
                    status="REAPPROVAL_REQUIRED",
                    prompt_korean=(
                        f"{cycle}회차 가격이 위임 한도를 {delta:,}원 초과했습니다 "
                        f"({plan.max_krw_per_cycle:,}원 → {live_quote.current_total_krw:,}원). 이번 회차를 승인할까요?"
                    ),
                    message="회차 한도 초과로 재승인 필요",
                )

            # 조건부 버전 갱신으로 회차 실행권을 원자적으로 확보
            cycle_key = f"{plan_id}:v{expected_version}:c{cycle}"
            claimed = session.execute(
                update(RecurringPlanRecord)
                .where(
                    RecurringPlanRecord.plan_id == plan_id,
                    RecurringPlanRecord.approval_version == expected_version,
                    RecurringPlanRecord.status == "ACTIVE",
                    RecurringPlanRecord.next_cycle_number == cycle,
                )
                .values(next_cycle_number=cycle + 1)
            )
            if claimed.rowcount != 1:
                return RecurringCycleOutcome(
                    plan_id=plan_id,
                    cycle_number=cycle,
                    status="CANCELLED",
                    message="해제 또는 동시 실행이 먼저 반영되어 회차 결제를 중단했습니다.",
                )

            order = OrderRecord(
                order_id=f"ord_{uuid4().hex[:12]}",
                buyer_id=buyer_id,
                quote_id=f"rec-quote:{cycle_key}",
                quote_version=live_quote.quote_version,
                product_key=plan.product_key,
                title=f"{plan.title} ({cycle}회차)",
                seller=plan.seller,
                quantity=1,
                currency=live_quote.currency.upper(),
                amount_minor=live_quote.current_amount_minor,
                total_krw=live_quote.current_total_krw,
                points_used_krw=live_quote.current_points_used_krw,
                payment_route="recurring_card",
                status="PAYMENT_IN_PROGRESS",
            )
            attempt = PaymentAttemptRecord(
                attempt_id=f"att_{uuid4().hex[:12]}",
                order_id=order.order_id,
                buyer_id=buyer_id,
                idempotency_key=f"idem:{cycle_key}",
                recurring_cycle_key=cycle_key,
                provider=pg.provider_name,
                amount_minor=live_quote.current_amount_minor,
                currency=live_quote.currency.upper(),
                status="INITIATED",
            )
            session.add(order)
            session.add(attempt)
            try:
                session.commit()
            except IntegrityError:
                session.rollback()
                return RecurringCycleOutcome(
                    plan_id=plan_id,
                    cycle_number=cycle,
                    status="ALREADY_EXECUTED",
                    message="이미 실행된 반복 회차입니다.",
                )
            order_id = order.order_id
            attempt_id = attempt.attempt_id
            idem_key = attempt.idempotency_key

        pg_reply = pg.charge(
            attempt_id=attempt_id,
            idempotency_key=idem_key,
            amount_minor=live_quote.current_amount_minor,
            currency=live_quote.currency.upper(),
            payment_method="recurring_card",
            order_id=order_id,
        )
        with self.db.session() as session:
            db_order = session.get(OrderRecord, order_id)
            db_attempt = session.get(PaymentAttemptRecord, attempt_id)
            assert db_order is not None and db_attempt is not None
            if pg_reply.outcome == PgOutcome.APPROVED:
                db_order.status = "CONFIRMED"
                db_attempt.status = "CONFIRMED"
                db_attempt.tx_id = pg_reply.tx_id
                status = "EXECUTED"
                msg = f"반복 구매 {cycle}회차 주문이 확정되었습니다."
            elif pg_reply.outcome == PgOutcome.TIMEOUT:
                db_order.status = "RESULT_PENDING"
                db_attempt.status = "RESULT_PENDING"
                status = "RESULT_PENDING"
                msg = "응답 지연으로 결과 확인 중 상태입니다."
            else:
                db_order.status = "PAYMENT_FAILED"
                db_attempt.status = "FAILED"
                status = "FAILED"
                msg = f"결제 실패: {pg_reply.message}"
            session.commit()
            return RecurringCycleOutcome(
                plan_id=plan_id,
                cycle_number=cycle,
                status=status,
                order_id=order_id,
                tx_id=pg_reply.tx_id,
                message=msg,
            )

    def get_audit_logs(self, buyer_id: str, order_id: str | None = None) -> list[AuditLogRecord]:
        with self.db.session() as session:
            stmt = select(AuditLogRecord).where(AuditLogRecord.buyer_id == buyer_id)
            if order_id is not None:
                stmt = stmt.where(AuditLogRecord.order_id == order_id)
            return list(session.scalars(stmt.order_by(AuditLogRecord.id.asc())).all())
