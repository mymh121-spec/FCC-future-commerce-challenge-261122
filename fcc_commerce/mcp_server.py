"""FCC 261122 공식 MCP(Model Context Protocol) 서버.

architecture.md 원칙("조회 기능과 주문·결제 실행 기능은 서로 다른 권한으로 노출한다")을 준수하여
기본 모드(enable_execution_tools=False)에서는 조회·계산·비교 도구만 등록하고,
주문·승인·결제 실행 도구는 명시적 옵트인 시에만 노출한다.

실행: python -m fcc_commerce.mcp_server
"""

from __future__ import annotations

import json
from decimal import Decimal
from typing import Any

from mcp.server import MCPServer
from mcp.types import ToolAnnotations

from fcc_commerce.bias_benchmark import run_framing_bias_benchmark
from fcc_commerce.browser_verifier import extract_structured_offer_from_html
from fcc_commerce.bundle_optimizer import run_bundle_optimizer_demo
from fcc_commerce.card_benefits import (
    CardType,
    ConditionCheck,
    UserCardContext,
    builtin_korean_card_rules,
    evaluate_card_benefit,
)
from fcc_commerce.card_catalog_loader import audit_reference_catalogs
from fcc_commerce.carrier_tracking import build_unified_shipment_timeline
from fcc_commerce.checkout_pipeline import run_full_lifecycle_demo
from fcc_commerce.cross_border import (
    compare_cross_border_routes,
    compare_overseas_payment_paths,
    estimate_korean_import_tax,
)
from fcc_commerce.customs_unipass import parse_unipass_cargo_xml
from fcc_commerce.evalops_hallucination import run_hallucination_evalops_suite
from fcc_commerce.feed_ingestor import ingest_merchant_csv_feed
from fcc_commerce.kr_shipping_rules import estimate_kr_domestic_shipping
from fcc_commerce.llm_bias_eval import run_multi_model_bias_suite
from fcc_commerce.models import PointPolicy
from fcc_commerce.multimodal_intake import parse_receipt_or_label_text
from fcc_commerce.nl_parser import parse_purchase_request
from fcc_commerce.onchain_verifier import verify_onchain_receipt
from fcc_commerce.order_engine import LiveQuoteCheck, OrderWorkflowEngine
from fcc_commerce.payment_optimizer import (
    Coupon,
    CouponKind,
    PaymentMethodSpec,
    PointAccountState,
    optimize_payment_paths,
)
from fcc_commerce.pg_adapters import MockPaymentGateway
from fcc_commerce.pii_guard import analyze_pii_entities, redact_sensitive_text
from fcc_commerce.product_matcher import MatchableItem, cluster_cross_market_items
from fcc_commerce.repository import CommerceDatabase
from fcc_commerce.scenario_runner import run_all_compliance_scenarios
from fcc_commerce.semantic_search import HybridSearchIndex, SearchableCatalogItem
from fcc_commerce.unit_normalizer import normalize_product_spec
from fcc_commerce.voice_stt import normalize_korean_voice_transcript


def build_mcp_server(
    *,
    enable_execution_tools: bool = False,
    db_url: str = ":memory:",
) -> MCPServer:
    """조회 전용(기본) 또는 승인·실행 포함 MCP 서버 인스턴스를 생성한다."""
    server = MCPServer(
        name="fcc-future-commerce-agent",
        instructions=(
            "한국 국내 및 해외 직구 상품 비교, 단위 정규화, 쿠폰/포인트/카드 혜택 최적화, "
            "한국 수입 관부가세 및 배대지 경로 계산, 통관 XML 분석 도구입니다."
        ),
    )
    read_only = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True)

    @server.tool(
        name="parse_korean_purchase_request",
        description="한국어 자연어 구매 요청에서 상품명·수량·규격·예산·수령 기한(Asia/Seoul)·포인트 정책을 추출한다.",
        annotations=read_only,
    )
    def tool_parse_request(text: str) -> str:
        parsed = parse_purchase_request(text)
        return json.dumps(parsed.model_dump(mode="json"), ensure_ascii=False)

    @server.tool(
        name="normalize_product_specification",
        description="상품명에서 용량(ml/L), 중량(g/kg), 묶음 수량, 저장 용량, 모델 코드를 정규화한다.",
        annotations=read_only,
    )
    def tool_normalize_spec(title: str, requested_quantity: int = 1) -> str:
        spec = normalize_product_spec(title, requested_quantity=requested_quantity)
        return json.dumps(spec.model_dump(mode="json"), ensure_ascii=False)

    @server.tool(
        name="estimate_korean_customs_tax",
        description="한국 해외직구 목록통관($200/$150) 면세 판정과 관세·부가세·고가 시계 개별소비세를 추정한다.",
        annotations=read_only,
    )
    def tool_estimate_customs(
        goods_and_local_usd: str,
        intl_shipping_usd: str = "0",
        usd_to_krw: str = "1400",
        dispatch_country: str = "US",
        category: str = "general",
        fta_origin_verified: bool = False,
    ) -> str:
        res = estimate_korean_import_tax(
            goods_and_local_usd=Decimal(goods_and_local_usd),
            intl_shipping_usd=Decimal(intl_shipping_usd),
            usd_to_krw=Decimal(usd_to_krw),
            dispatch_country=dispatch_country,
            category=category,
            fta_origin_verified=fta_origin_verified,
        )
        return json.dumps(res.model_dump(mode="json"), ensure_ascii=False)

    @server.tool(
        name="compare_us_forwarder_routes",
        description="미국 상품의 한국 직배송과 주별 배대지(OR/DE 면세 vs CA/WA 과세) 총비용 및 도착일을 비교한다.",
        annotations=read_only,
    )
    def tool_compare_routes(
        title: str,
        seller: str,
        item_price_usd: str,
        weight_kg: str = "1.0",
        usd_to_krw: str = "1400",
        category: str = "general",
        direct_shipping_usd: str | None = None,
        rejected_forwarder_ids: list[str] | None = None,
    ) -> str:
        cands = compare_cross_border_routes(
            product_key="mcp-item",
            title=title,
            seller=seller,
            product_url="https://example.test/item",
            item_price_usd=Decimal(item_price_usd),
            weight_kg=Decimal(weight_kg),
            usd_to_krw=Decimal(usd_to_krw),
            category=category,
            direct_shipping_usd=Decimal(direct_shipping_usd) if direct_shipping_usd is not None else None,
            rejected_forwarder_ids=set(rejected_forwarder_ids or []),
        )
        return json.dumps([c.model_dump(mode="json") for c in cands], ensure_ascii=False)

    @server.tool(
        name="optimize_korean_payment_paths",
        description="공통 쿠폰·추가 쿠폰·보유 포인트(승인 한도 vs 실제 잔액) 조합별 지금 낼 금액을 계산한다.",
        annotations=read_only,
    )
    def tool_optimize_payment(
        item_subtotal_krw: int,
        shipping_krw: int = 0,
        common_coupon_krw: int = 0,
        extra_coupon_krw: int = 0,
        approved_points: int = 0,
        actual_points: int = 0,
        point_policy: str = "unspecified",
        budget_krw: int | None = None,
    ) -> str:
        coupons: list[Coupon] = []
        if common_coupon_krw > 0:
            coupons.append(
                Coupon(
                    coupon_id="common",
                    name=f"공통 쿠폰 {common_coupon_krw:,}원",
                    kind=CouponKind.UNIVERSAL,
                    flat_discount_krw=common_coupon_krw,
                    apply_order=1,
                )
            )
        if extra_coupon_krw > 0:
            coupons.append(
                Coupon(
                    coupon_id="extra",
                    name=f"추가 쿠폰 {extra_coupon_krw:,}원",
                    kind=CouponKind.ADDITIONAL,
                    flat_discount_krw=extra_coupon_krw,
                    apply_order=2,
                    exclusive_with_points=True,
                )
            )
        methods = [PaymentMethodSpec(method_id="card", name="일반 카드 결제")]
        res = optimize_payment_paths(
            item_subtotal_krw=item_subtotal_krw,
            shipping_krw=shipping_krw,
            payment_methods=methods,
            coupons=coupons,
            points=PointAccountState(
                approved_limit_points=approved_points,
                actual_available_points=actual_points,
            ),
            budget_krw=budget_krw,
            point_policy=PointPolicy(point_policy),
        )
        return json.dumps(res.model_dump(mode="json"), ensure_ascii=False)

    @server.tool(
        name="evaluate_korean_card_benefits",
        description="국내 기업/판매처 카드 혜택(즉시할인·조건부 청구할인·법인크레딧 적립)을 카드번호 없이 판정한다.",
        annotations=read_only,
    )
    def tool_evaluate_card(
        merchant: str,
        cart_payable_krw: int,
        card_type: str = "personal",
        payment_channel: str = "direct_card",
        prior_month_met: str = "unknown",
    ) -> str:
        ctx = UserCardContext(
            card_name="조회 대상 카드",
            card_type=CardType(card_type),
            payment_channel=payment_channel,
            prior_month_met=ConditionCheck(prior_month_met),
        )
        out = [
            evaluate_card_benefit(r, ctx, merchant=merchant, cart_payable_krw=cart_payable_krw).model_dump(mode="json")
            for r in builtin_korean_card_rules()
        ]
        return json.dumps(out, ensure_ascii=False)

    @server.tool(
        name="compare_overseas_pg_vs_stablecoin",
        description="해외 PG 카드 결제와 스테이블코인(USDC/EURC/JPYC) 지갑 결제의 원화 총액을 비교한다.",
        annotations=read_only,
    )
    def tool_compare_overseas_pay(
        foreign_amount: str,
        foreign_currency: str = "USD",
        fiat_krw_per_unit: str = "1400",
        stablecoin_symbol: str = "USDC",
        stablecoin_krw_per_unit: str = "1402",
        held_stablecoin_balance: str = "0",
        network_gas_krw: int = 50,
    ) -> str:
        items = compare_overseas_payment_paths(
            foreign_amount=Decimal(foreign_amount),
            foreign_currency=foreign_currency,
            fiat_krw_per_unit=Decimal(fiat_krw_per_unit),
            stablecoin_symbol=stablecoin_symbol,
            stablecoin_krw_per_unit=Decimal(stablecoin_krw_per_unit),
            held_stablecoin_balance=Decimal(held_stablecoin_balance),
            network_gas_krw=network_gas_krw,
        )
        return json.dumps([i.model_dump(mode="json") for i in items], ensure_ascii=False)

    @server.tool(
        name="parse_unipass_clearance_xml",
        description="관세청 UNI-PASS 화물통관진행정보 XML 응답에서 통관 단계와 보완 서류 요구를 추출한다.",
        annotations=read_only,
    )
    def tool_parse_unipass(xml_text: str) -> str:
        return json.dumps(parse_unipass_cargo_xml(xml_text).model_dump(mode="json"), ensure_ascii=False)

    @server.tool(
        name="run_framing_bias_benchmark",
        description="무료배송 표현 및 후보 순서 변경 24회 동률 공정성 벤치마크를 실행한다.",
        annotations=read_only,
    )
    def tool_bias_benchmark() -> str:
        return json.dumps(run_framing_bias_benchmark().model_dump(mode="json"), ensure_ascii=False)

    @server.tool(
        name="run_compliance_verification",
        description="FCC 설계 문서 1~5단계의 12개 핵심 완료 기준을 일괄 검증한다.",
        annotations=read_only,
    )
    def tool_verify_all() -> str:
        return json.dumps(run_all_compliance_scenarios().model_dump(mode="json"), ensure_ascii=False)

    @server.tool(
        name="ingest_merchant_csv_feed",
        description="비공개 API 판매처의 CSV 상품 피드를 공통 규격으로 변환하고 누락률·만료건을 측정한다.",
        annotations=read_only,
    )
    def tool_ingest_feed(csv_text: str, seller_id: str, seller_name: str) -> str:
        res = ingest_merchant_csv_feed(csv_text, seller_id=seller_id, seller_name=seller_name)
        return json.dumps(res.model_dump(mode="json"), ensure_ascii=False)

    @server.tool(
        name="redact_sensitive_text",
        description="LLM 입력이나 로그에서 개인통관고유부호·카드번호·연락처·개인키를 마스킹한다.",
        annotations=read_only,
    )
    def tool_redact_pii(text: str) -> str:
        redacted, kinds = redact_sensitive_text(text)
        return json.dumps({"redacted_text": redacted, "detected_types": kinds}, ensure_ascii=False)

    @server.tool(
        name="match_cross_market_products",
        description="여러 국가·판매처의 상품 후보를 GTIN·모델코드·규격·유사도로 동일 상품 그룹으로 묶는다.",
        annotations=read_only,
    )
    def tool_match_products(items_json: str) -> str:
        raw_list = json.loads(items_json)
        items = [MatchableItem(**row) for row in raw_list]
        clusters = cluster_cross_market_items(items)
        return json.dumps([c.model_dump(mode="json") for c in clusters], ensure_ascii=False)

    @server.tool(
        name="run_multi_model_bias_suite",
        description="FCC 결정론 엔진과 편향 시뮬레이션 모델 간 무료배송·순서 편향 비교 벤치마크를 실행한다.",
        annotations=read_only,
    )
    def tool_multi_model_bias() -> str:
        rep = run_multi_model_bias_suite()
        return json.dumps(rep.model_dump(mode="json"), ensure_ascii=False)

    @server.tool(
        name="estimate_kr_domestic_shipping_eta",
        description="한국 우편번호의 도서산간 추가배송비와 주문 마감 시각 기준 한국 도착 예정 범위를 계산한다.",
        annotations=read_only,
    )
    def tool_kr_shipping_eta(
        postal_code: str,
        base_shipping_krw: int = 3000,
        cutoff_kst: str = "15:00",
    ) -> str:
        est = estimate_kr_domestic_shipping(
            postal_code=postal_code,
            base_shipping_krw=base_shipping_krw,
            cutoff_kst=cutoff_kst,
        )
        return json.dumps(est.model_dump(mode="json"), ensure_ascii=False)

    @server.tool(
        name="audit_reference_catalogs",
        description="reference_data 기준표(관세·배대지·도서산간·카드 혜택)의 확인 예정일과 만료 규칙을 감사한다.",
        annotations=read_only,
    )
    def tool_audit_catalogs() -> str:
        return json.dumps(audit_reference_catalogs().model_dump(mode="json"), ensure_ascii=False)

    @server.tool(
        name="run_full_lifecycle_demo",
        description="1~5단계 전체 구매 라이프사이클(자연어·재견적·결제·승인·합배송 부분환불·정산)을 실행한다.",
        annotations=read_only,
    )
    def tool_lifecycle_demo() -> str:
        return json.dumps(run_full_lifecycle_demo().model_dump(mode="json"), ensure_ascii=False)

    @server.tool(
        name="analyze_korean_pii",
        description="한국어 텍스트에서 PCCC·Luhn 검증 카드번호·연락처·계좌·도로명주소 구간을 탐지하고 마스킹한다.",
        annotations=read_only,
    )
    def tool_analyze_pii(text: str, strict_luhn: bool = True) -> str:
        rep = analyze_pii_entities(text, strict_luhn=strict_luhn)
        return json.dumps(rep.model_dump(mode="json"), ensure_ascii=False)

    @server.tool(
        name="verify_onchain_erc20_receipt",
        description="멀티체인 ERC-20 스테이블코인 영수증의 Transfer 로그와 컨펌 깊이를 검증한다.",
        annotations=read_only,
    )
    def tool_verify_onchain(
        receipt_json: str,
        chain: str,
        token_symbol: str,
        expected_recipient: str,
        expected_amount_raw: int,
        latest_block_number: int | None = None,
    ) -> str:
        res = verify_onchain_receipt(
            json.loads(receipt_json),
            chain=chain,
            token_symbol=token_symbol,
            expected_recipient=expected_recipient,
            expected_amount_raw=expected_amount_raw,
            latest_block_number=latest_block_number,
        )
        return json.dumps(res.model_dump(mode="json"), ensure_ascii=False)

    @server.tool(
        name="extract_storefront_offer_html",
        description="HTML 페이지에서 JSON-LD·OpenGraph·배송비/품절 문구를 추출해 구조화 상품 견적 스냅샷을 반환한다.",
        annotations=read_only,
    )
    def tool_extract_html(html: str, page_url: str, market: str = "KR") -> str:
        snap = extract_structured_offer_from_html(html, page_url=page_url, market=market)
        return json.dumps(snap.model_dump(mode="json"), ensure_ascii=False)

    @server.tool(
        name="normalize_korean_voice_transcript",
        description="한국어 음성 인식 결과에서 음차된 영문 모델명(WH-1000XM5·갤럭시 S26 등)과 규격 단위를 보정한다.",
        annotations=read_only,
    )
    def tool_normalize_voice(raw_text: str) -> str:
        return json.dumps(normalize_korean_voice_transcript(raw_text).model_dump(mode="json"), ensure_ascii=False)

    @server.tool(
        name="optimize_multi_item_bundle_demo",
        description="다품목 장바구니의 판매처 무료배송·쿠폰·해외 면세 분할 전역 최적화 데모를 실행한다.",
        annotations=read_only,
    )
    def tool_bundle_demo() -> str:
        return json.dumps(run_bundle_optimizer_demo().model_dump(mode="json"), ensure_ascii=False)

    @server.tool(
        name="hybrid_semantic_product_search",
        description="BM25와 다국어 개념·문자 n-gram 벡터 코사인 결합으로 후보 상품 목록을 시맨틱 검색한다.",
        annotations=read_only,
    )
    def tool_hybrid_search(query: str, catalog_json: str, top_k: int = 5) -> str:
        items = [SearchableCatalogItem(**row) for row in json.loads(catalog_json)]
        hits = HybridSearchIndex(items).search(query, top_k=top_k)
        return json.dumps([h.model_dump(mode="json") for h in hits], ensure_ascii=False)

    @server.tool(
        name="parse_receipt_or_barcode_intake",
        description="영수증·가격표 OCR 텍스트에서 유효 EAN-13/UPC-A 바코드·모델코드·규격·가격을 추출한다.",
        annotations=read_only,
    )
    def tool_multimodal_intake(ocr_text: str) -> str:
        return json.dumps(parse_receipt_or_label_text(ocr_text).model_dump(mode="json"), ensure_ascii=False)

    @server.tool(
        name="build_unified_shipment_timeline",
        description="해외 특송·UNI-PASS 통관 XML·국내 택배 이벤트를 단일 배송 추적 타임라인으로 병합한다.",
        annotations=read_only,
    )
    def tool_shipment_timeline(
        order_id: str,
        intl_tracking_no: str = "",
        kr_tracking_no: str = "",
        unipass_xml: str = "",
    ) -> str:
        customs = parse_unipass_cargo_xml(unipass_xml) if unipass_xml else None
        tl = build_unified_shipment_timeline(
            order_id=order_id,
            intl_tracking_no=intl_tracking_no or None,
            kr_tracking_no=kr_tracking_no or None,
            customs=customs,
        )
        return json.dumps(tl.model_dump(mode="json"), ensure_ascii=False)

    @server.tool(
        name="run_hallucination_evalops_suite",
        description="미확인 비용 날조·품절 오안내·PII 반사 유출을 평가하는 LLM 환각·거절 EvalOps 벤치마크를 실행한다.",
        annotations=read_only,
    )
    def tool_evalops_hallucination() -> str:
        return json.dumps(run_hallucination_evalops_suite().model_dump(mode="json"), ensure_ascii=False)

    if enable_execution_tools:
        db = CommerceDatabase(db_url)
        engine = OrderWorkflowEngine(db)
        pg = MockPaymentGateway()
        write_ann = ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=False)

        @server.tool(
            name="execute_approved_order_payment",
            description="[실행 권한 필요] 사용자가 발급한 일회성 승인 토큰과 최신 견적으로 결제를 실행한다.",
            annotations=write_ann,
        )
        def tool_execute_order(
            buyer_id: str,
            order_id: str,
            raw_token: str,
            current_amount_minor: int,
            current_total_krw: int,
            currency: str = "KRW",
        ) -> str:
            res = engine.execute_approved_payment(
                buyer_id=buyer_id,
                order_id=order_id,
                raw_token=raw_token,
                live_quote=LiveQuoteCheck(
                    current_amount_minor=current_amount_minor,
                    current_total_krw=current_total_krw,
                    currency=currency,
                ),
                pg=pg,
            )
            return json.dumps(res.model_dump(mode="json"), ensure_ascii=False)

    return server


def main(args: list[str] | None = None) -> Any:
    server = build_mcp_server(enable_execution_tools=False)
    return server.run(transport="stdio")


if __name__ == "__main__":
    main()
