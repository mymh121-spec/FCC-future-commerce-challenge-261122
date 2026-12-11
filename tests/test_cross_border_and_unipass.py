"""Phase 3 해외 직구 관부가세, WA DOR 세율, 배대지 거절 폴백, 합배송 합산과세, 스테이블코인, UNI-PASS 테스트."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from fcc_commerce.cross_border import (
    ConsolidationParcel,
    compare_consolidation,
    compare_cross_border_routes,
    compare_overseas_payment_paths,
    estimate_korean_import_tax,
    parse_wa_dor_response,
)
from fcc_commerce.customs_unipass import PcccVerificationRecord, parse_unipass_cargo_xml


def test_korean_import_tax_de_minimis_and_luxury_watch_tax():
    # 미국발 전자기기 $190 <= $200 목록통관 면세
    us_elec = estimate_korean_import_tax(
        goods_and_local_usd=Decimal("190"),
        intl_shipping_usd=Decimal("20"),
        usd_to_krw=Decimal("1400"),
        dispatch_country="US",
        category="electronics",
    )
    assert us_elec.is_duty_free is True
    assert us_elec.total_import_tax_krw == 0

    # 미국발 식품 $190 > $150 일반통관 과세
    us_food = estimate_korean_import_tax(
        goods_and_local_usd=Decimal("190"),
        intl_shipping_usd=Decimal("20"),
        usd_to_krw=Decimal("1400"),
        dispatch_country="US",
        category="food_beverage",
    )
    assert us_food.is_duty_free is False
    assert us_food.import_duty_krw > 0
    assert us_food.import_vat_krw > 0

    # 고가 시계(200만원 초과) 개별소비세+교육세 반영
    rolex = estimate_korean_import_tax(
        goods_and_local_usd=Decimal("5000"),
        intl_shipping_usd=Decimal("100"),
        usd_to_krw=Decimal("1400"),
        dispatch_country="US",
        category="watch",
    )
    assert rolex.luxury_tax_krw > 0
    assert rolex.total_import_tax_krw == rolex.import_duty_krw + rolex.import_vat_krw + rolex.luxury_tax_krw


def test_wa_dor_parser_and_forwarder_rejection_fallback():
    # thinking.md 실제 호출 결과 샘플
    parsed = parse_wa_dor_response("LocationCode=3406 Rate=.098 ResultCode=2")
    assert parsed.location_code == "3406"
    assert parsed.rate == Decimal("0.098")
    assert parsed.needs_address_confirmation is True

    # 오레곤 배대지 주소 거절 시 해당 경로는 탈락하고 직배송·델라웨어 등 대체 경로가 유지된다.
    routes = compare_cross_border_routes(
        product_key="pen-1",
        title="만년필",
        seller="US Pen Shop",
        product_url="https://example.test/pen",
        item_price_usd=Decimal("180"),
        weight_kg=Decimal("0.6"),
        usd_to_krw=Decimal("1400"),
        category="stationery",
        direct_shipping_usd=Decimal("30"),
        direct_transit_days=(4, 6),
        rejected_forwarder_ids={"us-or-taxfree"},
    )
    by_id = {r.candidate_id: r for r in routes}
    assert by_id["pen-1:us-or-taxfree"].rejection_reasons
    assert "거절" in by_id["pen-1:us-or-taxfree"].rejection_reasons[0]
    assert by_id["pen-1:us-de-taxfree"].total_to_door_krw is not None
    # 무세 주(DE 0%)가 과세 주(WA 9.8%)보다 $180 상품에서 더 저렴하다.
    assert by_id["pen-1:us-de-taxfree"].total_to_door_krw < by_id["pen-1:us-wa-seattle"].total_to_door_krw


def test_consolidation_savings_vs_combined_customs_tax_and_urgent_split():
    now = datetime(2026, 12, 11, 9, 0, tzinfo=timezone.utc)

    # 1) 소액 2건($50 + $50 = $100 <= $200): 합배송이 국제운임을 절감
    cheap = compare_consolidation(
        [
            ConsolidationParcel(
                order_id="O1",
                title="상품1",
                goods_and_local_usd=Decimal("50"),
                weight_kg=Decimal("0.5"),
                warehouse_arrival_date=now,
            ),
            ConsolidationParcel(
                order_id="O2",
                title="상품2",
                goods_and_local_usd=Decimal("50"),
                weight_kg=Decimal("0.5"),
                warehouse_arrival_date=now + timedelta(days=2),
            ),
        ],
        forwarder_id="us-or-taxfree",
        usd_to_krw=Decimal("1400"),
    )
    assert cheap.recommended_strategy == "consolidate"
    assert cheap.net_savings_krw > 0
    assert cheap.triggers_combined_customs_tax is False

    # 2) 각 $120(개별 면세) -> 합산 $240(> $200 합산과세 발생!): 개별 배송이 유리
    combined_tax = compare_consolidation(
        [
            ConsolidationParcel(
                order_id="O3",
                title="신발1",
                goods_and_local_usd=Decimal("120"),
                weight_kg=Decimal("0.8"),
                category="footwear",
                warehouse_arrival_date=now,
            ),
            ConsolidationParcel(
                order_id="O4",
                title="신발2",
                goods_and_local_usd=Decimal("120"),
                weight_kg=Decimal("0.8"),
                category="footwear",
                warehouse_arrival_date=now + timedelta(days=1),
            ),
        ],
        forwarder_id="us-or-taxfree",
        usd_to_krw=Decimal("1400"),
    )
    assert combined_tax.triggers_combined_customs_tax is True
    assert combined_tax.recommended_strategy == "ship_individually"
    assert combined_tax.net_savings_krw < 0

    # 3) 긴급 기한 충돌 -> split_urgent 권장
    urgent = compare_consolidation(
        [
            ConsolidationParcel(
                order_id="O5",
                title="긴급 상품",
                goods_and_local_usd=Decimal("40"),
                weight_kg=Decimal("0.4"),
                warehouse_arrival_date=now,
                kr_deadline=now + timedelta(days=6),
            ),
            ConsolidationParcel(
                order_id="O6",
                title="늦게 도착 상품",
                goods_and_local_usd=Decimal("40"),
                weight_kg=Decimal("0.4"),
                warehouse_arrival_date=now + timedelta(days=5),
            ),
        ],
        forwarder_id="us-or-taxfree",
        usd_to_krw=Decimal("1400"),
    )
    assert urgent.recommended_strategy == "split_urgent"


def test_overseas_payment_comparison_and_unipass_xml_and_pccc():
    paths = compare_overseas_payment_paths(
        foreign_amount=Decimal("100"),
        foreign_currency="USD",
        fiat_krw_per_unit=Decimal("1400"),
        card_fx_markup_bps=120,
        stablecoin_symbol="USDC",
        stablecoin_krw_per_unit=Decimal("1402"),
        held_stablecoin_balance=Decimal("100"),
        network_gas_krw=50,
    )
    # 보유 USDC 100개로 전액 결제(140,250원) < 카드 수수료 1.2% 포함(141,680원)
    assert paths[0].method == "stablecoin_direct"
    assert paths[0].total_krw == 140250
    assert paths[1].total_krw == 141680

    # 가스비 미확인 시 자동 실행 제외
    unknown_gas = compare_overseas_payment_paths(
        foreign_amount=Decimal("100"),
        foreign_currency="USD",
        fiat_krw_per_unit=Decimal("1400"),
        stablecoin_symbol="USDC",
        stablecoin_krw_per_unit=Decimal("1402"),
        network_gas_krw=None,
    )
    sc = next(p for p in unknown_gas if p.method == "stablecoin_direct")
    assert sc.auto_execution_eligible is False

    # 관세청 UNI-PASS XML 파싱(보완 요구 감지)
    xml = """<?xml version="1.0" encoding="UTF-8"?>
    <cargCsclPrgsInfoQryRtnVo>
      <tCnt>1</tCnt>
      <cargCsclPrgsInfoQryVo>
        <cargMtNo>26KCS0000123456</cargMtNo>
        <hblNo>HBL999</hblNo>
        <prnm>FOUNTAIN PEN</prnm>
        <prgsStts>통관보류</prgsStts>
        <csclPrgsStts>서류보완요구</csclPrgsStts>
        <etprDt>20261210</etprDt>
      </cargCsclPrgsInfoQryVo>
      <cargCsclPrgsInfoDtlQryVo>
        <cargTrcnRelaBsopTpcd>통관보류(서류제출)</cargTrcnRelaBsopTpcd>
        <prcsDttm>20261211093000</prcsDttm>
        <shedNm>인천공항 특송물류센터</shedNm>
        <rlbrCn>구매영수증 및 가격자료 보완 제출 필요</rlbrCn>
      </cargCsclPrgsInfoDtlQryVo>
    </cargCsclPrgsInfoQryRtnVo>
    """
    status = parse_unipass_cargo_xml(xml)
    assert status.cargo_mgmt_no == "26KCS0000123456"
    assert status.supplement_required is True
    assert any("구매영수증" in doc for doc in status.supplement_documents)

    pccc = PcccVerificationRecord(buyer_id="buyer-A", verified_valid=True, expires_on=date(2026, 12, 25))
    warn, msg = pccc.needs_renewal_notice(today=date(2026, 12, 11))
    assert warn is True
    assert "14일" in msg
