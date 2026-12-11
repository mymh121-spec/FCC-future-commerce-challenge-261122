"""견적 버전 관리, 지역/수량 변경 시 자동 재견적 트리거, 조건 변경 동의 이력 세션.

DATA_SOURCES.md: "같은 상품이라도 지역이나 수량이 바뀌면 견적을 다시 구한다."
README.md: "조건 변경 답변을 주문 ID와 승인 버전에 연결한 뒤 새 견적을 구한다."
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class QuoteBinding(BaseModel):
    """견적이 유효하게 적용되는 대상 조건 스냅샷."""

    model_config = ConfigDict(frozen=True)

    product_key: str
    variant_id: str
    quantity: int = 1
    destination_postal_code: str = "04320"
    payment_method: str = "card"


class VersionedQuote(BaseModel):
    quote_id: str
    quote_version: int
    binding: QuoteBinding
    total_krw: int
    currency: str = "KRW"
    observed_at: datetime = Field(default_factory=_utc_now)
    valid_until: datetime | None = None


class RequoteCheck(BaseModel):
    needs_requote: bool
    reasons: list[str] = Field(default_factory=list)


class ConditionChangeConsent(BaseModel):
    order_id: str
    approval_version: int
    field: str
    old_value: Any
    new_value: Any
    accepted: bool
    decided_at: datetime = Field(default_factory=_utc_now)


class CartSessionManager:
    """구매자별 장바구니 견적 버전과 조건 변경 동의 기록을 관리한다."""

    def __init__(self, buyer_id: str):
        self.buyer_id = buyer_id
        self._quotes: dict[str, VersionedQuote] = {}
        self._consents: list[ConditionChangeConsent] = []

    def upsert_quote(
        self,
        *,
        quote_id: str,
        binding: QuoteBinding,
        total_krw: int,
        currency: str = "KRW",
        valid_until: datetime | None = None,
        now: datetime | None = None,
    ) -> VersionedQuote:
        existing = self._quotes.get(quote_id)
        next_version = 1 if existing is None else existing.quote_version + 1
        vq = VersionedQuote(
            quote_id=quote_id,
            quote_version=next_version,
            binding=binding,
            total_krw=total_krw,
            currency=currency.upper(),
            observed_at=now or _utc_now(),
            valid_until=valid_until,
        )
        self._quotes[quote_id] = vq
        return vq

    def check_validity(
        self,
        quote_id: str,
        requested: QuoteBinding,
        *,
        now: datetime | None = None,
    ) -> RequoteCheck:
        ts = now or _utc_now()
        current = self._quotes.get(quote_id)
        if current is None:
            return RequoteCheck(needs_requote=True, reasons=["저장된 견적이 없습니다."])

        reasons: list[str] = []
        if current.valid_until is not None and current.valid_until <= ts:
            reasons.append("견적 유효 시각이 만료되었습니다.")
        if current.binding.product_key != requested.product_key:
            reasons.append("상품이 변경되었습니다.")
        if current.binding.variant_id != requested.variant_id:
            reasons.append(f"옵션이 변경되었습니다 ({current.binding.variant_id} → {requested.variant_id}).")
        if current.binding.quantity != requested.quantity:
            reasons.append(f"수량이 변경되었습니다 ({current.binding.quantity}개 → {requested.quantity}개).")
        if current.binding.destination_postal_code != requested.destination_postal_code:
            reasons.append(
                f"배송 지역이 변경되었습니다 "
                f"({current.binding.destination_postal_code} → {requested.destination_postal_code})."
            )
        if current.binding.payment_method != requested.payment_method:
            reasons.append(
                f"결제수단이 변경되었습니다 ({current.binding.payment_method} → {requested.payment_method})."
            )
        return RequoteCheck(needs_requote=bool(reasons), reasons=reasons)

    def record_condition_consent(
        self,
        *,
        order_id: str,
        approval_version: int,
        field: str,
        old_value: Any,
        new_value: Any,
        accepted: bool,
        now: datetime | None = None,
    ) -> ConditionChangeConsent:
        rec = ConditionChangeConsent(
            order_id=order_id,
            approval_version=approval_version,
            field=field,
            old_value=old_value,
            new_value=new_value,
            accepted=accepted,
            decided_at=now or _utc_now(),
        )
        self._consents.append(rec)
        return rec

    def consents_for_order(self, order_id: str) -> list[ConditionChangeConsent]:
        return [c for c in self._consents if c.order_id == order_id]
