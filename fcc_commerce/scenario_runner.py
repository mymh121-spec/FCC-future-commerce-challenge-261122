"""README.md · architecture.md · DATA_SOURCES.md · thinking.md의 12개 핵심 완료 기준 일괄 검증 러너."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

from pydantic import BaseModel, Field

from fcc_commerce.agent_orchestrator import MainCommerceAgent
from fcc_commerce.bias_benchmark import run_framing_bias_benchmark
from fcc_commerce.cross_border import (
    ConsolidationParcel,
    compare_consolidation,
    compare_cross_border_routes,
    compare_overseas_payment_paths,
)
from fcc_commerce.envelope_crypto import InvalidTag, LocalAesGcmKeyWrapper, open_order_pii, seal_order_pii
from fcc_commerce.models import (
    AvailabilityStatus,
    CanonicalCandidate,
    ChargeStage,
    CostItem,
    CostKind,
    DeliveryLeg,
    MarketComparisonEngine,
    MoneyAmount,
    PointPolicy,
    PurchaseConstraints,
    VerificationStatus,
)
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
from fcc_commerce.unit_normalizer import normalize_product_spec, specs_compatible


class ComplianceCheckItem(BaseModel):
    check_id: str
    phase: str
    description: str
    passed: bool
    evidence: str


class ComplianceReport(BaseModel):
    total: int
    passed_count: int
    all_passed: bool
    checks: list[ComplianceCheckItem] = Field(default_factory=list)


def run_all_compliance_scenarios() -> ComplianceReport:
    now = datetime(2026, 12, 11, 10, 0, tzinfo=timezone.utc)
    checks: list[ComplianceCheckItem] = []

    def record(cid: str, phase: str, desc: str, ok: bool, evidence: str) -> None:
        checks.append(
            ComplianceCheckItem(check_id=cid, phase=phase, description=desc, passed=ok, evidence=evidence)
        )

    # P1-1: 국내 출고 해외 호출 0회 & 한국몰 해외 출고 라우팅
    dom = CanonicalCandidate(
        candidate_id="dom",
        source_quote_ref="q",
        product_key="p",
        title="국내 상품",
        seller="국내몰",
        market="KR",
        dispatch_country="KR",
        availability_status=AvailabilityStatus.AVAILABLE,
        checkout_amount=MoneyAmount(amount_minor=32000, currency="KRW"),
        delivery_legs=[
            DeliveryLeg(
                leg_name="국내",
                origin="KR",
                destination="KR",
                estimated_to=now + timedelta(days=2),
                is_kr_final_delivery=True,
            )
        ],
    )
    kr_abroad = CanonicalCandidate(
        candidate_id="kr-us",
        source_quote_ref="q2",
        product_key="p",
        title="한국몰 해외출고",
        seller="직구몰",
        market="KR",
        dispatch_country="US",
        availability_status=AvailabilityStatus.AVAILABLE,
        checkout_amount=MoneyAmount(amount_minor=25000, currency="KRW"),
        delivery_legs=[
            DeliveryLeg(
                leg_name="국제",
                origin="US",
                destination="KR",
                estimated_to=now + timedelta(days=6),
                is_kr_final_delivery=True,
            )
        ],
    )
    comp_eng = MarketComparisonEngine()
    r_dom = comp_eng.evaluate([dom], PurchaseConstraints(now=now), cross_border_enricher=lambda c: c)
    r_both = comp_eng.evaluate([dom, kr_abroad], PurchaseConstraints(now=now), cross_border_enricher=lambda c: c)
    record(
        "P1-1",
        "1. 시장별 입력·공통 비교",
        "국내 출고 해외 호출 0회 및 한국몰 해외 출고 국외 라우팅",
        r_dom.cross_border_calls_made == 0 and r_both.cross_border_calls_made == 1,
        f"국내전용 호출={r_dom.cross_border_calls_made}회, 혼합 호출={r_both.cross_border_calls_made}회",
    )

    # P1-2: 이중 합산 방지 & 미확인 비용 총액 차단
    c_inc = CanonicalCandidate(
        candidate_id="inc",
        source_quote_ref="q",
        product_key="p",
        title="운임포함",
        seller="해외",
        market="US",
        dispatch_country="US",
        checkout_amount=MoneyAmount(amount_minor=25000, currency="KRW"),
        cost_items=[
            CostItem(charge_id="s", kind=CostKind.INTL_SHIPPING, amount_minor=10000, included_in_checkout=True),
            CostItem(
                charge_id="t",
                kind=CostKind.IMPORT_DUTY,
                amount_minor=None,
                charge_stage=ChargeStage.CUSTOMS_LATER,
                status=VerificationStatus.UNKNOWN,
                label="수입세",
            ),
        ],
    ).recompute_totals()
    record(
        "P1-2",
        "1. 시장별 입력·공통 비교",
        "청구액 포함 운임 이중 합산 방지 및 수입세 미확인 시 총액 보류",
        c_inc.known_subtotal_krw == 25000 and c_inc.total_to_door_krw is None,
        f"known_subtotal={c_inc.known_subtotal_krw}원, total={c_inc.total_to_door_krw}",
    )

    # P1-3: 무료배송 표현·순서 24회 편향 벤치마크
    bias = run_framing_bias_benchmark()
    record(
        "P1-3",
        "1. 시장별 입력·공통 비교",
        "무료배송 표현·후보 순서 변경 24회 동률 공정성 통과",
        bias.passed,
        f"{bias.fair_tie_trials}/{bias.total_trials} 공정 동률 (invariance={bias.framing_invariance_rate})",
    )

    # P1-4: 12개 -> 6개 규격 불일치 및 자연어 파싱
    sp12 = normalize_product_spec("생수 500ml x 12병")
    sp6 = normalize_product_spec("생수 500ml x 6병")
    ok_pack, _ = specs_compatible(sp12, sp6)
    nl = parse_purchase_request("생수 두 묶음을 금요일까지 2만 원 안에서 사줘", now=now)
    record(
        "P1-4",
        "1. 시장별 입력·공통 비교",
        "묶음 수량(12→6) 불일치 제외 및 자연어 구매 조건 구조화",
        (not ok_pack) and nl.requested_quantity == 2 and nl.budget_krw == 20000,
        f"spec_compatible={ok_pack}, keyword={nl.keyword}, qty={nl.requested_quantity}, budget={nl.budget_krw}",
    )

    # P2-1: README 50,000원 가상 견적 표
    coupons = [
        Coupon(coupon_id="c1", name="공통 2000", kind=CouponKind.UNIVERSAL, flat_discount_krw=2000, apply_order=1),
        Coupon(
            coupon_id="c2",
            name="추가 3000",
            kind=CouponKind.ADDITIONAL,
            flat_discount_krw=3000,
            apply_order=2,
            exclusive_with_points=True,
        ),
    ]
    methods = [PaymentMethodSpec(method_id="card", name="카드")]
    full_pts = PointAccountState(approved_limit_points=6000, actual_available_points=6000)
    p_pres = optimize_payment_paths(
        item_subtotal_krw=47000,
        shipping_krw=3000,
        payment_methods=methods,
        coupons=coupons,
        points=full_pts,
        point_policy=PointPolicy.PRESERVE,
        now=now,
    )
    p_cash = optimize_payment_paths(
        item_subtotal_krw=47000,
        shipping_krw=3000,
        payment_methods=methods,
        coupons=coupons,
        points=full_pts,
        point_policy=PointPolicy.MINIMIZE_CASH,
        now=now,
    )
    pres_v = p_pres.selected.cash_now_krw if p_pres.selected else None
    cash_v = p_cash.selected.cash_now_krw if p_cash.selected else None
    record(
        "P2-1",
        "2. 국내 구매·결제 경로",
        "포인트 정책별 최적 경로 전환 (45,000원+0P vs 42,000원+6,000P)",
        pres_v == 45000 and cash_v == 42000,
        f"보존={pres_v}원, 현금최소={cash_v}원",
    )

    # P2-2: 포인트 잔액 부족(6000 vs 2000) + 미래 적립 한도 제외
    short_pts = PointAccountState(approved_limit_points=6000, actual_available_points=2000)
    p_short = optimize_payment_paths(
        item_subtotal_krw=47000,
        shipping_krw=3000,
        payment_methods=methods,
        coupons=coupons,
        points=short_pts,
        point_policy=PointPolicy.MINIMIZE_CASH,
        now=now,
    )
    reward_card = [PaymentMethodSpec(method_id="c", name="적립카드", future_reward_krw=2000)]
    p_over = optimize_payment_paths(
        item_subtotal_krw=51000,
        shipping_krw=0,
        payment_methods=reward_card,
        budget_krw=50000,
        now=now,
    )
    record(
        "P2-2",
        "2. 국내 구매·결제 경로",
        "포인트 잔액 부족 재계산 및 미래 적립 한도 차감 금지",
        any(p.points_used_krw == 6000 for p in p_short.rejected_paths) and p_over.selected is None,
        f"6000P 탈락 확인, 51,000원(적립2,000P) 한도초과 차단={p_over.selected is None}",
    )

    # P2-3: 쿠폰 만료 시 유효 후보 대체
    exp_coupons = [
        coupons[0],
        coupons[1].model_copy(update={"valid_until": now - timedelta(seconds=1)}),
    ]
    p_exp = optimize_payment_paths(
        item_subtotal_krw=47000,
        shipping_krw=3000,
        payment_methods=methods,
        coupons=exp_coupons,
        points=PointAccountState(),
        point_policy=PointPolicy.PRESERVE,
        now=now,
    )
    exp_v = p_exp.selected.cash_now_krw if p_exp.selected else None
    record(
        "P2-3",
        "2. 국내 구매·결제 경로",
        "쿠폰 만료 시 남은 유효 경로(48,000원) 자동 대체",
        exp_v == 48000,
        f"만료 후 선택 금액={exp_v}원",
    )

    # P3-1: 배대지 거절 폴백 + 배대지 도착일만 있을 때 한국 수령일 미확인
    cb_routes = compare_cross_border_routes(
        product_key="pen",
        title="만년필",
        seller="US Shop",
        product_url="https://example.test",
        item_price_usd=Decimal("180"),
        weight_kg=Decimal("0.6"),
        usd_to_krw=Decimal("1400"),
        category="stationery",
        direct_shipping_usd=Decimal("25"),
        rejected_forwarder_ids={"us-or-taxfree"},
        forwarder_arrival_only_ids={"us-de-taxfree"},
        now=now,
    )
    by_id = {c.candidate_id: c for c in cb_routes}
    or_rej = bool(by_id["pen:us-or-taxfree"].rejection_reasons)
    de_arr = by_id["pen:us-de-taxfree"].arrival_status
    record(
        "P3-1",
        "3. 국외 구매·배대지·합배송",
        "배대지 주소 거절 제외 및 한국 최종 수령일 미확인 분리",
        or_rej and de_arr == VerificationStatus.UNKNOWN,
        f"OR거절={or_rej}, DE한국도착={de_arr.value}",
    )

    # P3-2: 합배송 합산과세 경고
    cons = compare_consolidation(
        [
            ConsolidationParcel(
                order_id="O1",
                title="신발1",
                goods_and_local_usd=Decimal("120"),
                weight_kg=Decimal("0.8"),
                category="footwear",
                warehouse_arrival_date=now,
            ),
            ConsolidationParcel(
                order_id="O2",
                title="신발2",
                goods_and_local_usd=Decimal("120"),
                weight_kg=Decimal("0.8"),
                category="footwear",
                warehouse_arrival_date=now + timedelta(days=1),
            ),
        ],
        usd_to_krw=Decimal("1400"),
    )
    record(
        "P3-2",
        "3. 국외 구매·배대지·합배송",
        "합배송 합산과세 자동 탐지 및 개별 배송 권고",
        cons.triggers_combined_customs_tax and cons.recommended_strategy == "ship_individually",
        f"합산과세={cons.triggers_combined_customs_tax}, 권장={cons.recommended_strategy}, "
        f"절감={cons.net_savings_krw:+,}원",
    )

    # P3-3: 국외 조회 실패 시 국내 결과 보존 + 해외 PG vs 스테이블코인 비교
    def flaky_search(market: str, keyword: str, limit: int = 5):
        if market == "KR":
            return {
                "market": "KR",
                "items": [
                    {
                        "title": "생수 2L x 6병",
                        "url": "https://kr.test/1",
                        "price": {"amount": "12000", "currency": "KRW"},
                        "shipping": {"amount": "0", "currency": "KRW"},
                        "seller": "국내몰",
                        "market": "KR",
                        "dispatch_country": "KR",
                        "kr_direct_shipping": "not_applicable",
                    }
                ],
                "errors": {},
            }
        raise RuntimeError("해외 API 장애")

    agent = MainCommerceAgent(
        search_fn=flaky_search,
        rates_fn=lambda: {"fiat": {"USD": {"krw_per_unit": "1400"}}, "stablecoins": {}},
    )
    rep = agent.plan_and_compare("생수", explicit_markets=["KR", "US"], now=now)
    ov_pay = compare_overseas_payment_paths(
        foreign_amount=Decimal("100"),
        foreign_currency="USD",
        fiat_krw_per_unit=Decimal("1400"),
        stablecoin_symbol="USDC",
        stablecoin_krw_per_unit=Decimal("1402"),
        held_stablecoin_balance=Decimal("100"),
        network_gas_krw=50,
    )
    us_failed = any(s.market == "US" and s.status == "failed" for s in rep.market_statuses)
    record(
        "P3-3",
        "3. 국외 구매·배대지·합배송",
        "국외 조회 실패 시 국내 후보 유지 및 해외 PG vs 스테이블코인 비교",
        len(rep.comparison.eligible) == 1 and us_failed and ov_pay[0].method == "stablecoin_direct",
        f"국내적격={len(rep.comparison.eligible)}, 최선해외결제={ov_pay[0].method}({ov_pay[0].total_krw:,}원)",
    )

    # P4-1: 일회성 승인 + 타임아웃 후 중복 웹훅 2건에도 1회 확정
    db = CommerceDatabase(":memory:")
    wf = OrderWorkflowEngine(db)
    pg = MockPaymentGateway()
    ord1 = wf.create_order(
        buyer_id="u1",
        quote_id="q1",
        product_key="pk",
        title="상품",
        seller="몰",
        amount_minor=30000,
        total_krw=30000,
        payment_route="card",
    )
    apr = wf.issue_one_time_approval(buyer_id="u1", order_id=ord1.order_id, max_krw_limit=30000, now=now)
    pg.next_behavior = "timeout_after_charge"
    live_30k = LiveQuoteCheck(current_amount_minor=30000, current_total_krw=30000)
    out_t = wf.execute_approved_payment(
        buyer_id="u1",
        order_id=ord1.order_id,
        raw_token=apr.raw_token,
        live_quote=live_30k,
        pg=pg,
        now=now,
    )
    wh1 = wf.process_payment_webhook(
        provider=pg.provider_name,
        event_id="ev-1",
        order_id=ord1.order_id,
        tx_id="tx1",
        event_type="PAYMENT_SUCCEEDED",
    )
    wh2 = wf.process_payment_webhook(
        provider=pg.provider_name,
        event_id="ev-1",
        order_id=ord1.order_id,
        tx_id="tx1",
        event_type="PAYMENT_SUCCEEDED",
    )
    record(
        "P4-1",
        "4. 일회성 승인·멱등성 결제",
        "응답 유실('결과 확인 중') 후 중복 성공 알림 2건에도 1회 확정",
        out_t.status == "RESULT_PENDING" and (not wh1.duplicate) and wh2.duplicate and pg.charge_call_count == 1,
        f"초기={out_t.status}, wh1_dup={wh1.duplicate}, wh2_dup={wh2.duplicate}, PG호출={pg.charge_call_count}회",
    )

    # P5-1: 반복 구매 승인 해제 중단 + AEAD 봉투 암호화 복사 차단
    plan = wf.create_recurring_plan(
        buyer_id="u1",
        product_key="water",
        title="생수",
        seller="마트",
        max_krw_per_cycle=20000,
    )
    wf.cancel_recurring_plan(buyer_id="u1", plan_id=plan.plan_id, expected_version=1)
    rec_out = wf.execute_recurring_cycle(
        buyer_id="u1",
        plan_id=plan.plan_id,
        expected_version=1,
        live_quote=LiveQuoteCheck(current_amount_minor=15000, current_total_krw=15000),
        pg=pg,
        now=now,
    )
    wrapper = LocalAesGcmKeyWrapper()
    env = seal_order_pii("서울역 405", buyer_id="u1", order_id="ord-1", field_purpose="addr", wrapper=wrapper)
    cross_blocked = False
    try:
        open_order_pii(env, buyer_id="u1", order_id="ord-2", field_purpose="addr", wrapper=wrapper)
    except InvalidTag:
        cross_blocked = True
    record(
        "P5-1",
        "5. 반복 구매·개인정보 보호",
        "반복 승인 해제 시 실행 중단 및 AEAD 암호문 타 주문 복사 차단",
        rec_out.status == "CANCELLED" and cross_blocked,
        f"반복실행={rec_out.status}, 타주문복사차단={cross_blocked}",
    )

    passed_n = sum(1 for item in checks if item.passed)
    return ComplianceReport(
        total=len(checks),
        passed_count=passed_n,
        all_passed=(passed_n == len(checks)),
        checks=checks,
    )
