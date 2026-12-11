"""Phase 2 결제 경로 최적화(README 가상 견적 표) 및 국내 카드 혜택·PyMuPDF PDF 파서 테스트."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import fitz  # PyMuPDF

from fcc_commerce.card_benefits import (
    BenefitKind,
    CardType,
    ConditionCheck,
    UserCardContext,
    builtin_korean_card_rules,
    evaluate_card_benefit,
    extract_card_rules_from_pdf,
)
from fcc_commerce.models import PointPolicy
from fcc_commerce.payment_optimizer import (
    Coupon,
    CouponKind,
    PaymentMethodSpec,
    PointAccountState,
    optimize_payment_paths,
)


def _readme_setup(
    *,
    actual_points: int = 6000,
    approved_points: int = 6000,
    extra_expired: bool = False,
    now: datetime | None = None,
):
    ts = now or datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc)
    coupons = [
        Coupon(
            coupon_id="common-2k",
            name="공통 쿠폰 2,000원",
            kind=CouponKind.UNIVERSAL,
            flat_discount_krw=2000,
            apply_order=1,
        ),
        Coupon(
            coupon_id="extra-3k",
            name="추가 쿠폰 3,000원",
            kind=CouponKind.ADDITIONAL,
            flat_discount_krw=3000,
            apply_order=2,
            exclusive_with_points=True,
            valid_until=(ts - timedelta(seconds=1)) if extra_expired else None,
        ),
    ]
    methods = [PaymentMethodSpec(method_id="card", name="일반 카드 결제")]
    points = PointAccountState(
        approved_limit_points=approved_points,
        actual_available_points=actual_points,
    )
    return coupons, methods, points, ts


def test_readme_virtual_quote_table_changes_by_point_policy():
    coupons, methods, points, ts = _readme_setup()

    preserve = optimize_payment_paths(
        item_subtotal_krw=47000,
        shipping_krw=3000,
        payment_methods=methods,
        coupons=coupons,
        points=points,
        point_policy=PointPolicy.PRESERVE,
        now=ts,
    )
    assert preserve.selected is not None
    assert preserve.selected.cash_now_krw == 45000
    assert preserve.selected.points_used_krw == 0

    min_cash = optimize_payment_paths(
        item_subtotal_krw=47000,
        shipping_krw=3000,
        payment_methods=methods,
        coupons=coupons,
        points=points,
        point_policy=PointPolicy.MINIMIZE_CASH,
        now=ts,
    )
    assert min_cash.selected is not None
    assert min_cash.selected.cash_now_krw == 42000
    assert min_cash.selected.points_used_krw == 6000

    unspecified = optimize_payment_paths(
        item_subtotal_krw=47000,
        shipping_krw=3000,
        payment_methods=methods,
        coupons=coupons,
        points=points,
        point_policy=PointPolicy.UNSPECIFIED,
        now=ts,
    )
    assert unspecified.needs_user_decision is True
    assert unspecified.decision_prompt is not None
    assert "3,000원" in unspecified.decision_prompt and "6,000P" in unspecified.decision_prompt


def test_data_sources_point_balance_shortfall_recalculates_partial_path():
    # DATA_SOURCES.md: 포인트 승인 6,000P, 실제 잔액 2,000P -> 6,000P 제외, 2,000P 기준 재계산
    coupons, methods, points, ts = _readme_setup(approved_points=6000, actual_points=2000)
    res = optimize_payment_paths(
        item_subtotal_krw=47000,
        shipping_krw=3000,
        payment_methods=methods,
        coupons=coupons,
        points=points,
        point_policy=PointPolicy.MINIMIZE_CASH,
        now=ts,
    )
    assert any(p.points_used_krw == 6000 and not p.eligible for p in res.rejected_paths)
    partial_paths = [p for p in res.eligible_paths if p.points_used_krw == 2000]
    assert len(partial_paths) >= 1
    assert partial_paths[0].cash_now_krw == 46000
    # 현금 최소화 기준으로 추가쿠폰(45,000원, 0P)이 2,000P 부분사용(46,000원)보다 유리하므로 추가쿠폰 선택
    assert res.selected is not None
    assert res.selected.cash_now_krw == 45000


def test_future_reward_never_reduces_budget_limit_and_expired_coupon_falls_back():
    # DATA_SOURCES.md: 50,000원 한도, 최종 지출 51,000원, 미래 적립 2,000P -> 한도 초과
    methods = [PaymentMethodSpec(method_id="card", name="적립 카드", future_reward_krw=2000)]
    over = optimize_payment_paths(
        item_subtotal_krw=51000,
        shipping_krw=0,
        payment_methods=methods,
        budget_krw=50000,
    )
    assert over.selected is None
    assert len(over.rejected_paths) == 1
    assert "한도 초과" in over.rejected_paths[0].rejection_reasons[0]

    # 추가 쿠폰 만료 시 남은 유효 경로(공통 쿠폰 2,000원 적용 48,000원)로 대체
    coupons, base_methods, points, ts = _readme_setup(extra_expired=True)
    fallback = optimize_payment_paths(
        item_subtotal_krw=47000,
        shipping_krw=3000,
        payment_methods=base_methods,
        coupons=coupons,
        points=points,
        point_policy=PointPolicy.PRESERVE,
        now=ts,
    )
    assert fallback.selected is not None
    assert fallback.selected.cash_now_krw == 48000


def test_korean_card_benefits_and_pymupdf_pdf_rule_extraction():
    rules = {r.rule_id: r for r in builtin_korean_card_rules()}

    # 법인카드는 개인 전용 판매처 즉시할인에서 제외, KB 대한항공 법인크레딧은 향후 적립으로 계산
    corp_ctx = UserCardContext(
        card_name="KB 법인",
        card_type=CardType.CORPORATE,
        payment_channel="direct_card",
    )
    res_promo = evaluate_card_benefit(
        rules["sample-merchant-instant-5pct"],
        corp_ctx,
        merchant="나이키 코리아",
        cart_payable_krw=150000,
        purchase_date=date(2026, 12, 11),
    )
    assert not res_promo.applicable
    assert any("카드 유형 제외" in r for r in res_promo.exclusion_reasons)

    res_kb = evaluate_card_benefit(
        rules["kb-koreanair-corp-credit-2025"],
        corp_ctx,
        merchant="나이키 코리아",
        cart_payable_krw=150000,
        purchase_date=date(2026, 12, 11),
    )
    assert res_kb.applicable
    assert res_kb.checkout_payable_krw == 150000  # 향후 적립은 결제액에서 빼지 않음
    assert res_kb.future_reward_amount == Decimal("50")  # 150,000 / 3,000 = 50 크레딧

    # 전월 실적 미확인 시 청구할인 혜택가는 '조건부' 표시
    personal_unknown = UserCardContext(
        card_name="현대카드",
        card_type=CardType.PERSONAL,
        payment_channel="direct_card",
        prior_month_met=ConditionCheck.UNKNOWN,
        enrollment_status=ConditionCheck.UNKNOWN,
    )
    res_billing = evaluate_card_benefit(
        rules["sample-billing-7pct-conditional"],
        personal_unknown,
        merchant="나이키 코리아",
        cart_payable_krw=200000,
        purchase_date=date(2026, 12, 11),
    )
    assert res_billing.applicable
    assert res_billing.checkout_payable_krw == 200000
    assert res_billing.benefit_price_krw == 186000
    assert res_billing.benefit_price_conditional is True
    assert len(res_billing.conditional_assumptions) >= 2

    # PyMuPDF로 인메모리 2페이지 PDF 생성 후 추출 검증
    doc = fitz.open()
    p1 = doc.new_page()
    p1.insert_text(
        (72, 72),
        "Online Mall 5% instant discount\n5% 즉시할인 최대 3만원 (법인카드 제외)",
        fontname="korea",
    )
    p2 = doc.new_page()
    p2.insert_text(
        (72, 72),
        "전월 실적 30만원 이상 응모 필수\n온라인 7% 청구할인 최대 20,000원\n3,000원당 1 법인크레딧 적립",
        fontname="korea",
    )
    pdf_bytes = doc.tobytes()
    doc.close()

    extracted = extract_card_rules_from_pdf(pdf_bytes)
    assert len(extracted) >= 3
    p1_instant = [e for e in extracted if e.page_number == 1 and e.detected_kind == BenefitKind.INSTANT_DISCOUNT]
    assert p1_instant and p1_instant[0].rate_bps == 500 and p1_instant[0].cap_krw == 30000
    assert p1_instant[0].excludes_corporate is True

    p2_billing = [e for e in extracted if e.page_number == 2 and e.detected_kind == BenefitKind.BILLING_DISCOUNT]
    assert p2_billing and p2_billing[0].rate_bps == 700 and p2_billing[0].cap_krw == 20000
    assert p2_billing[0].prior_month_krw == 300000 and p2_billing[0].requires_enrollment is True

    p2_credit = [e for e in extracted if e.page_number == 2 and e.detected_kind == BenefitKind.CORPORATE_CREDIT]
    assert p2_credit and p2_credit[0].reward_per_unit_krw == 3000
