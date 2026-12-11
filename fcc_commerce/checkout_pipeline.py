"""1~5단계 전체 구매 라이프사이클(자연어·배송·결제·승인·합배송 부분환불·정산) 오케스트레이터."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

from pydantic import BaseModel, Field

from fcc_commerce.cart_session import CartSessionManager, QuoteBinding
from fcc_commerce.cross_border import ConsolidationParcel, compare_consolidation
from fcc_commerce.kr_shipping_rules import estimate_kr_domestic_shipping
from fcc_commerce.models import PointPolicy
from fcc_commerce.nl_parser import parse_purchase_request
from fcc_commerce.order_engine import LiveQuoteCheck, OrderWorkflowEngine
from fcc_commerce.payment_optimizer import (
    Coupon,
    CouponKind,
    PaymentMethodSpec,
    PointAccountState,
    optimize_payment_paths,
)
from fcc_commerce.pg_adapters import MockPaymentGateway
from fcc_commerce.repository import CommerceDatabase
from fcc_commerce.settlement import SettlementReport, generate_settlement_report
from fcc_commerce.sqlite_migrations import ensure_migrations


class LifecycleDemoReport(BaseModel):
    parsed_keyword: str
    seoul_shipping_krw: int
    jeju_shipping_krw: int
    jeju_requote_triggered: bool
    selected_payment_cash_krw: int
    domestic_order_status: str
    consolidated_order1_status: str
    consolidated_order2_status: str
    consolidation_recommended: str
    settlement: SettlementReport
    schema_version: int
    steps_completed: list[str] = Field(default_factory=list)


def run_full_lifecycle_demo(
    *,
    db_url: str = ":memory:",
    request_text: str = "생수 두 묶음을 금요일까지 2만 원 안에서 포인트 아끼고 사줘",
) -> LifecycleDemoReport:
    """국내 배송(서울→제주 재견적) + 결제 최적화 + 승인 + 해외 합배송 부분 환불 + 정산 일괄 실행."""
    now = datetime(2026, 12, 11, 14, 0, tzinfo=timezone.utc)
    db = CommerceDatabase(db_url)
    schema_ver = ensure_migrations(db)
    engine = OrderWorkflowEngine(db)
    pg = MockPaymentGateway()
    steps: list[str] = []

    # 1) 자연어 요청 파싱
    parsed = parse_purchase_request(request_text, now=now)
    steps.append(
        f"자연어 파싱 완료: keyword={parsed.keyword}, "
        f"qty={parsed.requested_quantity}, budget={parsed.budget_krw}"
    )

    # 2) 서울역 vs 제주 도서산간 배송비 및 재견적 트리거 검증
    seoul = estimate_kr_domestic_shipping(postal_code="04320", base_shipping_krw=3000, now=now)
    jeju = estimate_kr_domestic_shipping(postal_code="63000", base_shipping_krw=3000, now=now)
    cart = CartSessionManager("buyer-e2e")
    b_seoul = QuoteBinding(product_key="water-2l", variant_id="2L-6x2", quantity=2, destination_postal_code="04320")
    b_jeju = QuoteBinding(product_key="water-2l", variant_id="2L-6x2", quantity=2, destination_postal_code="63000")
    cart.upsert_quote(quote_id="q-dom", binding=b_seoul, total_krw=16000 + seoul.total_shipping_krw, now=now)
    requote = cart.check_validity("q-dom", b_jeju, now=now)
    steps.append(
        f"배송지 변경 재견적 감지={requote.needs_requote} "
        f"(서울 {seoul.total_shipping_krw}원 → 제주 {jeju.total_shipping_krw}원)"
    )

    # 3) 결제 경로 최적화 (포인트 보존 정책)
    pay_opt = optimize_payment_paths(
        item_subtotal_krw=16000,
        shipping_krw=seoul.total_shipping_krw,
        payment_methods=[PaymentMethodSpec(method_id="card", name="일반 카드")],
        coupons=[
            Coupon(
                coupon_id="c1",
                name="공통 1,000원",
                kind=CouponKind.UNIVERSAL,
                flat_discount_krw=1000,
                apply_order=1,
            ),
            Coupon(
                coupon_id="c2",
                name="추가 2,000원",
                kind=CouponKind.ADDITIONAL,
                flat_discount_krw=2000,
                apply_order=2,
                exclusive_with_points=True,
            ),
        ],
        points=PointAccountState(approved_limit_points=3000, actual_available_points=3000),
        budget_krw=parsed.budget_krw,
        point_policy=PointPolicy.PRESERVE,
        now=now,
    )
    assert pay_opt.selected is not None
    cash_krw = pay_opt.selected.cash_now_krw
    steps.append(f"결제 경로 선택: {pay_opt.selected.label} ({cash_krw:,}원)")

    # 4) 국내 주문 → 일회성 승인 → 멱등성 결제 확정
    dom_order = engine.create_order(
        buyer_id="buyer-e2e",
        quote_id="q-dom",
        product_key="water-2l",
        title="생수 2L×6병 (2묶음)",
        seller="국내마트A",
        amount_minor=cash_krw,
        total_krw=cash_krw,
        payment_route="card",
        is_affiliated=True,
        commission_bps=400,
    )
    apr_dom = engine.issue_one_time_approval(
        buyer_id="buyer-e2e",
        order_id=dom_order.order_id,
        max_krw_limit=20000,
        now=now,
    )
    dom_exec = engine.execute_approved_payment(
        buyer_id="buyer-e2e",
        order_id=dom_order.order_id,
        raw_token=apr_dom.raw_token,
        live_quote=LiveQuoteCheck(current_amount_minor=cash_krw, current_total_krw=cash_krw),
        pg=pg,
        now=now,
    )
    steps.append(f"국내 주문 확정: {dom_exec.status}")

    # 5) 해외 주문 2건 합배송 비교 + 체결 + 1건 부분 환불
    cons = compare_consolidation(
        [
            ConsolidationParcel(
                order_id="US-1",
                title="만년필",
                goods_and_local_usd=Decimal("60"),
                weight_kg=Decimal("0.4"),
                warehouse_arrival_date=now,
            ),
            ConsolidationParcel(
                order_id="US-2",
                title="잉크 세트",
                goods_and_local_usd=Decimal("40"),
                weight_kg=Decimal("0.5"),
                warehouse_arrival_date=now,
            ),
        ],
        forwarder_id="us-or-taxfree",
        usd_to_krw=Decimal("1400"),
    )
    us1 = engine.create_order(
        buyer_id="buyer-e2e",
        quote_id="q-us1",
        product_key="pen-us",
        title="미국 만년필",
        seller="Yoseka Stationery",
        amount_minor=6000,
        total_krw=84000,
        currency="USD",
        payment_route="foreign_pg",
        is_affiliated=True,
        commission_bps=500,
    )
    us2 = engine.create_order(
        buyer_id="buyer-e2e",
        quote_id="q-us2",
        product_key="ink-us",
        title="미국 잉크",
        seller="Yoseka Stationery",
        amount_minor=4000,
        total_krw=56000,
        currency="USD",
        payment_route="foreign_pg",
        is_affiliated=True,
        commission_bps=500,
    )
    for o in (us1, us2):
        a = engine.issue_one_time_approval(
            buyer_id="buyer-e2e",
            order_id=o.order_id,
            max_krw_limit=o.total_krw,
            now=now,
        )
        live_us = LiveQuoteCheck(current_amount_minor=o.amount_minor, current_total_krw=o.total_krw, currency="USD")
        engine.execute_approved_payment(
            buyer_id="buyer-e2e",
            order_id=o.order_id,
            raw_token=a.raw_token,
            live_quote=live_us,
            pg=pg,
            now=now,
        )
    engine.create_consolidated_shipment(
        buyer_id="buyer-e2e",
        order_ids=[us1.order_id, us2.order_id],
        forwarder_id="us-or-taxfree",
    )
    engine.request_refund(
        buyer_id="buyer-e2e",
        order_id=us1.order_id,
        amount_minor=1500,
        reason="패키지 손상 부분 환불",
        pg=pg,
    )
    steps.append(f"해외 합배송 체결 및 1건 부분 환불 완료 (전략={cons.recommended_strategy})")

    # 6) 제휴 수수료 정산 및 순수익 산출
    settlement = generate_settlement_report(db, data_refresh_cost_krw=300, ops_cost_krw=500)
    steps.append(
        f"제휴 정산 완료: 순수수료 {settlement.total_net_commission_krw:,}원, "
        f"순수익 {settlement.net_profit_krw:,}원"
    )

    return LifecycleDemoReport(
        parsed_keyword=parsed.keyword,
        seoul_shipping_krw=seoul.total_shipping_krw,
        jeju_shipping_krw=jeju.total_shipping_krw,
        jeju_requote_triggered=requote.needs_requote,
        selected_payment_cash_krw=cash_krw,
        domestic_order_status=engine.get_order("buyer-e2e", dom_order.order_id).status,
        consolidated_order1_status=engine.get_order("buyer-e2e", us1.order_id).status,
        consolidated_order2_status=engine.get_order("buyer-e2e", us2.order_id).status,
        consolidation_recommended=cons.recommended_strategy,
        settlement=settlement,
        schema_version=schema_ver,
        steps_completed=steps,
    )
