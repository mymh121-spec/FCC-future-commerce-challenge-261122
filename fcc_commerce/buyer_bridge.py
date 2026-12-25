"""기존 api_data/buyer_server.py(선호·피드백·저장견적)와 fcc_commerce 영구 주문 DB 통합 브리지."""

from __future__ import annotations

import hashlib
import json
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field
from sqlalchemy import select

from fcc_commerce.bridge import offer_dict_to_canonical, search_subtotal_krw
from fcc_commerce.kr_shipping_rules import estimate_kr_domestic_shipping
from fcc_commerce.models import FulfillmentRoute, to_minor_units
from fcc_commerce.order_engine import OrderWorkflowEngine
from fcc_commerce.repository import (
    CommerceDatabase,
    OrderRecord,
    PriceAlertRuleRecord,
    RecurringPlanRecord,
)

_API_DATA = Path(__file__).resolve().parent.parent / "api_data"
if str(_API_DATA) not in sys.path:
    sys.path.insert(0, str(_API_DATA))


class BuyerUnifiedContext(BaseModel):
    buyer_id: str
    preferences: dict[str, str] = Field(default_factory=dict)
    feedback_count: int = 0
    saved_quotes_count: int = 0
    recent_orders: list[dict[str, Any]] = Field(default_factory=list)
    active_recurring_plans: list[dict[str, Any]] = Field(default_factory=list)
    active_price_alerts: list[dict[str, Any]] = Field(default_factory=list)


def hydrate_buyer_context(buyer_id: str, db: CommerceDatabase) -> BuyerUnifiedContext:
    """구매자 ID 기준으로 선호·피드백·저장견적과 주문·반복구매·가격알림을 격리 조회한다."""
    import buyer_server

    prefs: dict[str, str] = {}
    feedback_cnt = 0
    quote_cnt = 0
    try:
        buyer_server.initialize()
        prefs, ratings = buyer_server.memory(buyer_id)
        feedback_cnt = len(ratings)
        quote_cnt = len(buyer_server.saved_quotes(buyer_id))
    except Exception:
        pass

    with db.session() as session:
        orders = session.scalars(
            select(OrderRecord)
            .where(OrderRecord.buyer_id == buyer_id)
            .order_by(OrderRecord.created_at.desc())
            .limit(20)
        ).all()
        plans = session.scalars(
            select(RecurringPlanRecord).where(
                RecurringPlanRecord.buyer_id == buyer_id,
                RecurringPlanRecord.status == "ACTIVE",
            )
        ).all()
        alerts = session.scalars(
            select(PriceAlertRuleRecord).where(
                PriceAlertRuleRecord.buyer_id == buyer_id,
                PriceAlertRuleRecord.status == "ACTIVE",
            )
        ).all()

    return BuyerUnifiedContext(
        buyer_id=buyer_id,
        preferences=prefs,
        feedback_count=feedback_cnt,
        saved_quotes_count=quote_cnt,
        recent_orders=[
            {
                "order_id": o.order_id,
                "title": o.title,
                "seller": o.seller,
                "total_krw": o.total_krw,
                "currency": o.currency,
                "payment_route": o.payment_route,
                "status": o.status,
            }
            for o in orders
        ],
        active_recurring_plans=[
            {
                "plan_id": p.plan_id,
                "title": p.title,
                "max_krw_per_cycle": p.max_krw_per_cycle,
                "next_cycle_number": p.next_cycle_number,
                "approval_version": p.approval_version,
            }
            for p in plans
        ],
        active_price_alerts=[
            {
                "alert_id": a.alert_id,
                "product_key": a.product_key,
                "title": a.title,
                "target_krw": a.target_krw,
            }
            for a in alerts
        ],
    )


def create_order_from_saved_quote(
    *,
    buyer_id: str,
    quote_id: str,
    saved_quote: dict[str, Any],
    engine: OrderWorkflowEngine,
    krw_rate: Decimal = Decimal("1"),
    payment_route: str = "card",
) -> OrderRecord:
    """buyer_server에 저장된 단일 옵션 견적 스냅샷을 주문 레코드로 승격한다."""
    raw_total = saved_quote.get("estimated_total") or saved_quote.get("price")
    if raw_total is None:
        raise ValueError("가격이 확정되지 않은 저장 견적은 주문으로 전환할 수 없습니다.")
    currency = str(saved_quote.get("currency") or "KRW").upper()
    total_dec = Decimal(str(raw_total))
    amount_minor = to_minor_units(total_dec, currency)
    total_krw = int(round(total_dec * (Decimal("1") if currency == "KRW" else krw_rate)))

    key_parts = [saved_quote.get("seller"), saved_quote.get("url"), saved_quote.get("option")]
    key_src = json.dumps(key_parts, ensure_ascii=False)
    product_key = hashlib.sha256(key_src.encode("utf-8")).hexdigest()[:16]

    return engine.create_order(
        buyer_id=buyer_id,
        quote_id=quote_id,
        product_key=product_key,
        title=f"{saved_quote.get('title', '상품')} ({saved_quote.get('option', '기본')})",
        seller=str(saved_quote.get("seller") or "판매처"),
        amount_minor=amount_minor,
        total_krw=total_krw,
        currency=currency,
        quantity=int(saved_quote.get("quantity") or 1),
        payment_route=payment_route,
    )


class SearchOfferOrderBundle(BaseModel):
    """검색 결과 단일 후보에서 생성된 주문 + 일회성 구매 승인 패키지."""

    order_id: str
    approval_id: str
    raw_token: str
    title: str
    seller: str
    market: str
    postal_code: str
    base_krw: int
    remote_surcharge_krw: int
    total_krw: int
    zone_label: str
    verification_required: list[str] = Field(default_factory=list)


def create_order_from_search_offer(
    *,
    buyer_id: str,
    item: dict[str, Any],
    engine: OrderWorkflowEngine,
    postal_code: str = "04320",
    rates: dict[str, Any] | None = None,
    quantity: int = 1,
    payment_route: str = "card",
    is_affiliated: bool = True,
    commission_bps: int = 300,
    ttl_seconds: int = 300,
    auto_approve: bool = True,
) -> SearchOfferOrderBundle:
    """
    실시간 검색 결과(direct_shipping dict)를 정규화해 국내 도서산간 배송비 반영 주문과 선택적 일회성 승인을 발급한다.
    """
    if not (len(postal_code) == 5 and postal_code.isdigit()):
        raise ValueError("한국 수령지 우편번호 5자리가 필요합니다.")
    if quantity < 1:
        raise ValueError("수량은 1 이상이어야 합니다.")

    cand = offer_dict_to_canonical(item, rates_payload=rates, requested_quantity=quantity)
    base_krw = search_subtotal_krw(cand)
    if base_krw is None and not item.get("price") and item.get("total_krw"):
        base_krw = int(item["total_krw"]) * quantity
    if base_krw is None or base_krw <= 0:
        raise ValueError("원화 기준 금액을 확인할 수 없는 검색 결과는 주문으로 생성할 수 없습니다.")

    if cand.fulfillment_route == FulfillmentRoute.DOMESTIC:
        kr_eta = estimate_kr_domestic_shipping(postal_code=postal_code, base_shipping_krw=0)
        remote_surcharge = kr_eta.remote_area_surcharge_krw
        zone_label = kr_eta.zone_label
    else:
        remote_surcharge = 0
        zone_label = "해외 직구 / 디지털 배송"

    total_krw = int(base_krw) + int(remote_surcharge)
    order = engine.create_order(
        buyer_id=buyer_id,
        quote_id=f"search:{cand.candidate_id}",
        product_key=cand.product_key,
        title=cand.title or "상품",
        seller=cand.seller,
        amount_minor=total_krw,
        total_krw=total_krw,
        currency="KRW",
        quantity=quantity,
        payment_route=payment_route,
        is_affiliated=is_affiliated,
        commission_bps=commission_bps,
    )
    approval_id = ""
    raw_token = ""
    if auto_approve:
        approval = engine.issue_one_time_approval(
            buyer_id=buyer_id,
            order_id=order.order_id,
            max_krw_limit=total_krw,
            ttl_seconds=ttl_seconds,
        )
        approval_id = approval.approval_id
        raw_token = approval.raw_token
    return SearchOfferOrderBundle(
        order_id=order.order_id,
        approval_id=approval_id,
        raw_token=raw_token,
        title=order.title,
        seller=order.seller,
        market=cand.market,
        postal_code=postal_code,
        base_krw=int(base_krw),
        remote_surcharge_krw=int(remote_surcharge),
        total_krw=total_krw,
        zone_label=zone_label,
        verification_required=list(cand.verification_required),
    )
