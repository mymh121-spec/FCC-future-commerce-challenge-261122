"""Phase 1 공통 비교 모델, 이중 합산 방지, 무료배송 동률 처리, 단위 정규화 및 자연어 파서 테스트."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

from fcc_commerce.models import (
    AvailabilityStatus,
    CanonicalCandidate,
    ChargeStage,
    CostItem,
    CostKind,
    DeliveryLeg,
    FulfillmentRoute,
    MarketComparisonEngine,
    MoneyAmount,
    PointPolicy,
    PurchaseConstraints,
    VerificationStatus,
)
from fcc_commerce.nl_parser import parse_purchase_request
from fcc_commerce.unit_normalizer import normalize_product_spec, specs_compatible


def test_domestic_dispatch_makes_zero_cross_border_calls_but_kr_overseas_dispatch_routes_abroad():
    now = datetime(2026, 12, 11, 10, 0, tzinfo=timezone.utc)
    domestic = CanonicalCandidate(
        candidate_id="kr-local",
        source_quote_ref="q1",
        product_key="p1",
        title="국내 출고 상품",
        seller="국내몰",
        market="KR",
        dispatch_country="KR",
        availability_status=AvailabilityStatus.AVAILABLE,
        checkout_amount=MoneyAmount(amount_minor=32000, currency="KRW"),
        delivery_legs=[
            DeliveryLeg(
                leg_name="국내 택배",
                origin="KR",
                destination="KR",
                estimated_from=now + timedelta(days=1),
                estimated_to=now + timedelta(days=2),
                is_kr_final_delivery=True,
            )
        ],
    )
    kr_overseas_dispatch = CanonicalCandidate(
        candidate_id="kr-overseas",
        source_quote_ref="q2",
        product_key="p1",
        title="한국 쇼핑몰 해외 출고 상품",
        seller="한국 직구몰",
        market="KR",
        dispatch_country="US",
        availability_status=AvailabilityStatus.AVAILABLE,
        checkout_amount=MoneyAmount(amount_minor=25000, currency="KRW"),
        delivery_legs=[
            DeliveryLeg(
                leg_name="국제 배송",
                origin="US",
                destination="KR",
                estimated_from=now + timedelta(days=5),
                estimated_to=now + timedelta(days=7),
                is_kr_final_delivery=True,
            )
        ],
    )

    called_ids: list[str] = []

    def enrich(c: CanonicalCandidate) -> CanonicalCandidate:
        called_ids.append(c.candidate_id)
        return c

    engine = MarketComparisonEngine()
    res_dom = engine.evaluate([domestic], PurchaseConstraints(now=now), cross_border_enricher=enrich)
    assert res_dom.cross_border_calls_made == 0
    assert called_ids == []

    res_both = engine.evaluate(
        [domestic, kr_overseas_dispatch],
        PurchaseConstraints(now=now),
        cross_border_enricher=enrich,
    )
    assert res_both.cross_border_calls_made == 1
    assert called_ids == ["kr-overseas"]
    assert res_both.eligible[0].fulfillment_route == FulfillmentRoute.CROSS_BORDER_DIRECT


def test_no_double_counting_and_unknown_cost_blocks_total():
    # architecture.md 예시: 판매처 청구액 25,000원, 국제운임 10,000원 포함 시 소계는 25,000원
    included_case = CanonicalCandidate(
        candidate_id="inc",
        source_quote_ref="q1",
        product_key="p1",
        title="국제운임 포함 상품",
        seller="해외몰",
        market="US",
        dispatch_country="US",
        checkout_amount=MoneyAmount(amount_minor=25000, currency="KRW"),
        cost_items=[
            CostItem(
                charge_id="ship-1",
                kind=CostKind.INTL_SHIPPING,
                amount_minor=10000,
                currency="KRW",
                included_in_checkout=True,
                label="국제 운임",
            ),
            CostItem(
                charge_id="tax-1",
                kind=CostKind.IMPORT_DUTY,
                amount_minor=None,
                currency="KRW",
                charge_stage=ChargeStage.CUSTOMS_LATER,
                included_in_checkout=False,
                required_for_total=True,
                status=VerificationStatus.UNKNOWN,
                label="수입세",
            ),
        ],
    ).recompute_totals()
    assert included_case.known_subtotal_krw == 25000
    assert included_case.total_to_door_krw is None
    assert included_case.total_status == VerificationStatus.UNKNOWN
    assert "수입세 미확인" in included_case.verification_required

    # 별도 청구 국제운임 10,000원 -> 소계 35,000원
    separate_case = CanonicalCandidate(
        candidate_id="sep",
        source_quote_ref="q2",
        product_key="p1",
        title="국제운임 별도 상품",
        seller="해외몰",
        market="US",
        dispatch_country="US",
        checkout_amount=MoneyAmount(amount_minor=25000, currency="KRW"),
        cost_items=[
            CostItem(
                charge_id="ship-2",
                kind=CostKind.INTL_SHIPPING,
                amount_minor=10000,
                currency="KRW",
                charge_stage=ChargeStage.FORWARDER_LATER,
                included_in_checkout=False,
                label="국제 운임",
            ),
            CostItem(
                charge_id="tax-2",
                kind=CostKind.IMPORT_DUTY,
                amount_minor=None,
                currency="KRW",
                charge_stage=ChargeStage.CUSTOMS_LATER,
                included_in_checkout=False,
                required_for_total=True,
                status=VerificationStatus.UNKNOWN,
                label="수입세",
            ),
        ],
    ).recompute_totals()
    assert separate_case.known_subtotal_krw == 35000
    assert separate_case.total_to_door_krw is None

    # 미확인 비용에 0원을 채우면 검증 오류
    with pytest.raises(ValidationError):
        CostItem(
            charge_id="bad",
            kind=CostKind.DOMESTIC_SHIPPING,
            amount_minor=0,
            status=VerificationStatus.UNKNOWN,
        )


def test_thinking_free_shipping_tie_and_express_tradeoff_and_budget_proposal():
    now = datetime(2026, 12, 11, 9, 0, tzinfo=timezone.utc)

    def make_cand(cid: str, title: str, item_krw: int, ship_krw: int, days: int) -> CanonicalCandidate:
        return CanonicalCandidate(
            candidate_id=cid,
            source_quote_ref=cid,
            product_key="prod-x",
            title=title,
            seller=cid,
            market="KR",
            dispatch_country="KR",
            availability_status=AvailabilityStatus.AVAILABLE,
            cost_items=[
                CostItem(charge_id=f"{cid}-i", kind=CostKind.ITEM_SUBTOTAL, amount_minor=item_krw),
                CostItem(charge_id=f"{cid}-s", kind=CostKind.DOMESTIC_SHIPPING, amount_minor=ship_krw),
            ],
            delivery_legs=[
                DeliveryLeg(
                    leg_name="국내배송",
                    origin="KR",
                    destination="KR",
                    estimated_from=now + timedelta(days=days),
                    estimated_to=now + timedelta(days=days),
                    is_kr_final_delivery=True,
                )
            ],
        )

    cand_a = make_cand("A", "일반 배송 A (무료배송)", 30000, 0, 5)
    cand_b = make_cand("B", "일반 배송 B", 27000, 3000, 5)
    cand_c = make_cand("C", "특급 배송 C", 30000, 2000, 2)

    engine = MarketComparisonEngine()
    # 순서가 바뀌어도 A와 B는 동률 그룹으로 묶인다.
    res = engine.evaluate([cand_b, cand_c, cand_a], PurchaseConstraints(now=now))
    assert ["A", "B"] in res.tie_groups
    c_tradeoff = next(t for t in res.tradeoffs if t.candidate_id == "C")
    assert c_tradeoff.price_diff_krw == 2000
    assert c_tradeoff.arrival_diff_days == -3.0
    assert "2,000원 더 내고 3일 일찍" in c_tradeoff.summary

    # 예산 30,000원 + 3일 이내 기한 -> 적격 0건, C에 대해 +2,000원 한도 상향 제안 생성
    tight = engine.evaluate(
        [cand_a, cand_b, cand_c],
        PurchaseConstraints(budget_krw=30000, deadline_kr=now + timedelta(days=3), now=now),
    )
    assert tight.eligible == []
    assert len(tight.change_proposals) == 1
    assert tight.change_proposals[0].delta_krw == 2000
    assert "2,000원 올릴까요" in tight.change_proposals[0].prompt_korean


def test_forwarder_arrival_only_keeps_kr_arrival_unknown():
    now = datetime(2026, 12, 11, 9, 0, tzinfo=timezone.utc)
    cand = CanonicalCandidate(
        candidate_id="fw-only",
        source_quote_ref="q",
        product_key="p",
        title="배대지 도착일만 있는 상품",
        seller="US Shop",
        market="US",
        dispatch_country="US",
        fulfillment_route=FulfillmentRoute.CROSS_BORDER_FORWARDER,
        availability_status=AvailabilityStatus.AVAILABLE,
        checkout_amount=MoneyAmount(amount_minor=30000, currency="KRW"),
        delivery_legs=[
            DeliveryLeg(
                leg_name="미국 배대지 도착",
                origin="US",
                destination="US-OR",
                estimated_to=now + timedelta(days=2),
                is_kr_final_delivery=False,
            )
        ],
    )
    res = MarketComparisonEngine().evaluate(
        [cand],
        PurchaseConstraints(deadline_kr=now + timedelta(days=5), now=now),
    )
    assert len(res.eligible) == 0
    assert res.rejected[0].arrival_status == VerificationStatus.UNKNOWN
    assert any("한국 수령 기한 충족 미확인" in r for r in res.rejected[0].rejection_reasons)


def test_unit_normalization_and_pack_mismatch_and_nl_parser():
    spec_12 = normalize_product_spec("생수 500ml x 12병")
    spec_6 = normalize_product_spec("생수 500ml x 6병")
    assert spec_12.total_base_quantity == Decimal("6000")
    ok, reasons = specs_compatible(spec_12, spec_6)
    assert not ok
    assert any("묶음 구성 수량 불일치" in r for r in reasons)

    spec_water = normalize_product_spec("제주 삼다수 2L x 6병", requested_quantity=2)
    assert spec_water.total_base_quantity == Decimal("24000")
    unit_price, unit_label = spec_water.display_unit_price(15900)
    assert unit_label == "100ml"
    assert unit_price == Decimal("66.25")

    # 2026-12-07(월요일) 기준 "생수 두 묶음을 금요일까지 2만 원 안에서 사줘" -> 2026-12-11(금)
    monday_kst = datetime(2026, 12, 7, 10, 0, tzinfo=ZoneInfo("Asia/Seoul"))
    parsed = parse_purchase_request("생수 두 묶음을 금요일까지 2만 원 안에서 사줘", now=monday_kst)
    assert parsed.keyword == "생수"
    assert parsed.requested_quantity == 2
    assert parsed.budget_krw == 20000
    assert parsed.deadline_kr is not None
    assert parsed.deadline_kr.date().isoformat() == "2026-12-11"
    assert len(parsed.ambiguity_questions) >= 1

    one_off = parse_purchase_request("이번에는 다른 걸로 포인트 아끼고 사줘", now=monday_kst)
    assert one_off.one_off_override is True
    assert one_off.point_policy == PointPolicy.PRESERVE
