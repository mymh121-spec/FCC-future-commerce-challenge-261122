"""검색 → 배송·관부가세·결제 최적화 견적 → 주문 → 승인 → 가상 결제·장애 디버깅 → 환불·정산 통합 E2E 서비스.

Streamlit UI, FastAPI REST 서버, CLI, 자동 회귀 테스트가 모두 이 단일 서비스를 통해
일관된 구매 흐름과 가상 결제 디버깅 트레이스를 공유한다.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from decimal import Decimal, DecimalException
from pathlib import Path
from typing import Any
from uuid import uuid4

from pydantic import BaseModel, Field

from api_data.offer_kind import PricePriority
from fcc_commerce.bridge import offer_dict_to_canonical, search_subtotal_krw
from fcc_commerce.cart_session import CartSessionManager, QuoteBinding
from fcc_commerce.cross_border import compare_overseas_payment_paths, estimate_korean_import_tax
from fcc_commerce.kr_shipping_rules import estimate_kr_domestic_shipping
from fcc_commerce.models import CURRENCY_ALIASES, CanonicalCandidate, FulfillmentRoute, PointPolicy, to_minor_units
from fcc_commerce.nl_parser import ParsedPurchaseRequest, parse_purchase_request
from fcc_commerce.onchain_verifier import (
    STABLECOIN_CONTRACTS,
    STABLECOIN_SYMBOLS,
    default_chain_for_token,
    order_minor_to_onchain_raw,
)
from fcc_commerce.order_engine import (
    ApprovalIssuance,
    LiveQuoteCheck,
    OrderDetailSummary,
    OrderWorkflowEngine,
    PaymentExecutionOutcome,
    WebhookOutcome,
)
from fcc_commerce.payment_optimizer import (
    Coupon,
    CouponKind,
    PaymentMethodSpec,
    PaymentOptimizationResult,
    PointAccountState,
    optimize_payment_paths,
)
from fcc_commerce.pg_adapters import MockPaymentGateway, MultiRailMockGateway
from fcc_commerce.repository import CommerceDatabase
from fcc_commerce.settlement import SettlementReport, generate_settlement_report

_REPO_ROOT = Path(__file__).resolve().parent.parent
_MOCK_SCENARIOS_PATH = _REPO_ROOT / "pp_data" / "mock_scenarios.json"
_API_DATA_PATH = _REPO_ROOT / "api_data"


def load_offline_rates_snapshot() -> dict[str, Any]:
    """외부 네트워크 없이 환산에 사용할 오프라인 기준 환율 스냅샷을 반환한다."""
    if _MOCK_SCENARIOS_PATH.is_file():
        data = json.loads(_MOCK_SCENARIOS_PATH.read_text(encoding="utf-8"))
        if isinstance(data.get("rates_snapshot"), dict):
            return data["rates_snapshot"]
    return {
        "quote_currency": "KRW",
        "sources": {"fiat": "내장 기준환율", "stablecoins": "내장 시세"},
        "fiat": {
            "USD": {"krw_per_unit": "1400.00", "rate_date": "2026-12-11"},
            "JPY": {"krw_per_unit": "9.30", "rate_date": "2026-12-11"},
            "EUR": {"krw_per_unit": "1520.00", "rate_date": "2026-12-11"},
        },
        "stablecoins": {
            "USDC": {"peg_currency": "USD", "krw_per_unit": "1402"},
            "USDT": {"peg_currency": "USD", "krw_per_unit": "1403"},
            "EURC": {"peg_currency": "EUR", "krw_per_unit": "1525"},
            "JPYC": {"peg_currency": "JPY", "krw_per_unit": "9.35"},
        },
        "errors": {},
    }


def builtin_mock_storefront_offers() -> list[dict[str, Any]]:
    """오프라인 디버깅·시연용 모의 상점 카탈로그(국내·해외 직구·스테이블코인 포함)."""
    offers: list[dict[str, Any]] = [
        {
            "market": "KR",
            "seller": "국내마트 A",
            "title": "제주 삼다수 생수 2L x 6병 (2묶음)",
            "url": "https://mock-kr.example.test/samdasoo-2l-12",
            "dispatch_country": "KR",
            "availability": "in_stock",
            "price": {"amount": "15900", "currency": "KRW"},
            "shipping": {"amount": "0", "currency": "KRW"},
            "category": "food_beverage",
            "keywords": ["생수", "삼다수", "물", "water"],
        },
        {
            "market": "KR",
            "seller": "국내마트 B",
            "title": "아이시스 8.0 생수 2L x 6병 (2묶음)",
            "url": "https://mock-kr.example.test/isis-2l-12",
            "dispatch_country": "KR",
            "availability": "in_stock",
            "price": {"amount": "12900", "currency": "KRW"},
            "shipping": {"amount": "3000", "currency": "KRW"},
            "category": "food_beverage",
            "keywords": ["생수", "아이시스", "물", "water"],
        },
        {
            "market": "KR",
            "seller": "국내 오디오몰",
            "title": "소니 무선 노이즈캔슬링 헤드폰 WH-1000XM5",
            "url": "https://mock-kr.example.test/sony-wh1000xm5",
            "dispatch_country": "KR",
            "availability": "in_stock",
            "price": {"amount": "389000", "currency": "KRW"},
            "shipping": {"amount": "0", "currency": "KRW"},
            "category": "electronics",
            "model_code": "WH-1000XM5",
            "keywords": ["헤드폰", "소니", "wh-1000xm5", "무선", "오디오"],
        },
        {
            "market": "KR",
            "seller": "삼성 공식파트너 KR",
            "title": "삼성 갤럭시 S26 256GB 자급제",
            "url": "https://mock-kr.example.test/galaxy-s26-256",
            "dispatch_country": "KR",
            "availability": "in_stock",
            "price": {"amount": "1199000", "currency": "KRW"},
            "shipping": {"amount": "0", "currency": "KRW"},
            "category": "electronics",
            "model_code": "SM-S941N",
            "keywords": ["갤럭시", "s26", "삼성", "스마트폰", "galaxy"],
        },
        {
            "market": "US",
            "seller": "Yoseka Stationery US",
            "title": "Pilot Custom 823 만년필 (F닙)",
            "url": "https://mock-us.example.test/pilot-custom-823",
            "dispatch_country": "US",
            "availability": "in_stock",
            "price": {"amount": "185.00", "currency": "USD"},
            "shipping": {"amount": "18.00", "currency": "USD"},
            "category": "stationery",
            "model_code": "CUSTOM-823",
            "keywords": ["만년필", "파일럿", "펜", "pen", "stationery"],
        },
        {
            "market": "JP",
            "seller": "Tokyo Watch Direct JP",
            "title": "롤렉스 서브마리너 데이트 126610LN (병행)",
            "url": "https://mock-jp.example.test/rolex-126610ln",
            "dispatch_country": "JP",
            "availability": "in_stock",
            "price": {"amount": "2150000", "currency": "JPY"},
            "shipping": {"amount": "8000", "currency": "JPY"},
            "category": "watch",
            "model_code": "126610LN",
            "keywords": ["롤렉스", "rolex", "시계", "서브마리너"],
        },
        {
            "market": "STABLECOIN",
            "seller": "Coinbase Shop (USDC)",
            "title": "소니 WH-1000XM5 (USDC 스테이블코인 결제 지원)",
            "url": "https://mock-sc.example.test/wh1000xm5-usdc",
            "dispatch_country": "US",
            "availability": "in_stock",
            "price": {"amount": "265.00", "currency": "USDC"},
            "shipping": {"amount": "15.00", "currency": "USDC"},
            "category": "electronics",
            "model_code": "WH-1000XM5",
            "merchant_tokens": ["USDC"],
            "keywords": ["헤드폰", "소니", "wh-1000xm5", "usdc", "스테이블코인", "coinbase"],
        },
        {
            "market": "STABLECOIN",
            "seller": "CryptoRefills KR (USDT)",
            "title": "네이버페이 포인트 기프트카드 70,000원권 (USDT 이메일 발송)",
            "url": "https://mock-sc.example.test/naverpay-gift-usdt",
            "dispatch_country": "KR",
            "availability": "in_stock",
            "price": {"amount": "50.00", "currency": "USDT"},
            "shipping": {"amount": "0.00", "currency": "USDT"},
            "category": "gift_card",
            "model_code": "NPAY-70K-USDT",
            "merchant_tokens": ["USDT"],
            "keywords": ["기프트카드", "상품권", "네이버페이", "usdt", "테더", "스테이블코인", "cryptorefills"],
        },
        {
            "market": "STABLECOIN",
            "seller": "KStore EU (EURC)",
            "title": "Lamy 2000 만년필 F닙 (EURC 결제 · 유럽 배대지)",
            "url": "https://mock-sc.example.test/lamy2000-eurc",
            "dispatch_country": "EE",
            "availability": "in_stock",
            "price": {"amount": "120.00", "currency": "EURC"},
            "shipping": {"amount": "18.00", "currency": "EURC"},
            "category": "stationery",
            "model_code": "LAMY-2000-F",
            "merchant_tokens": ["EURC"],
            "keywords": ["만년필", "라미", "lamy", "eurc", "유로", "스테이블코인", "kstore"],
        },
        {
            "market": "STABLECOIN",
            "seller": "JPYC EC (JPYC)",
            "title": "발뮤다 더 토스터 프로 K11A (JPYC Polygon 결제)",
            "url": "https://mock-sc.example.test/balmuda-k11a-jpyc",
            "dispatch_country": "JP",
            "availability": "in_stock",
            "price": {"amount": "12800", "currency": "JPYC"},
            "shipping": {"amount": "1200", "currency": "JPYC"},
            "category": "electronics",
            "model_code": "K11A-JP",
            "merchant_tokens": ["JPYC"],
            "keywords": ["토스터", "발뮤다", "일본", "jpyc", "엔화", "스테이블코인", "polygon"],
        },
    ]
    return offers


class FlowOfferSummary(BaseModel):
    candidate_id: str
    product_key: str
    market: str
    seller: str
    title: str
    fulfillment_route: str
    currency: str
    item_amount: str
    shipping_amount: str
    known_subtotal_krw: int | None
    verification_required: list[str] = Field(default_factory=list)
    raw_offer: dict[str, Any] = Field(default_factory=dict)


class FlowSearchResult(BaseModel):
    query_text: str
    parsed_request: ParsedPurchaseRequest
    source_mode: str  # "mock_catalog" | "live_search" | "provided"
    offers: list[FlowOfferSummary] = Field(default_factory=list)
    debug_notes: list[str] = Field(default_factory=list)


class FlowQuoteResult(BaseModel):
    quote_id: str
    buyer_id: str
    candidate_id: str
    product_key: str
    market: str
    seller: str
    title: str
    quantity: int
    postal_code: str
    zone_label: str
    currency: str
    fulfillment_route: str
    item_subtotal_krw: int
    base_shipping_krw: int
    remote_surcharge_krw: int
    estimated_import_tax_krw: int
    payment_route: str
    final_cash_krw: int
    final_points_used_krw: int
    final_amount_minor: int
    needs_user_decision: bool = False
    decision_prompt: str | None = None
    payment_optimization: PaymentOptimizationResult
    verification_required: list[str] = Field(default_factory=list)
    debug_breakdown: dict[str, Any] = Field(default_factory=dict)


class FlowPaymentDebugResult(BaseModel):
    outcome: PaymentExecutionOutcome
    order_detail: OrderDetailSummary
    pg_debug_trace: list[dict[str, Any]] = Field(default_factory=list)


class FlowRefundDebugResult(BaseModel):
    refund_id: str
    order_id: str
    amount_minor: int
    currency: str
    is_partial: bool
    status: str
    order_detail: OrderDetailSummary
    settlement: SettlementReport
    pg_debug_trace: list[dict[str, Any]] = Field(default_factory=list)


class UnifiedPurchaseFlowService:
    """검색 → 견적/결제최적화 → 주문 → 승인 → 가상결제·장애디버깅 → 환불·정산 통합 오케스트레이터."""

    def __init__(
        self,
        db: CommerceDatabase,
        *,
        pg: MockPaymentGateway | MultiRailMockGateway | None = None,
        rates: dict[str, Any] | None = None,
    ):
        self.db = db
        self.engine = OrderWorkflowEngine(db)
        self.pg: Any = pg or MultiRailMockGateway()
        self.rates = rates or load_offline_rates_snapshot()
        self._sessions: dict[str, CartSessionManager] = {}
        self._quotes: dict[str, FlowQuoteResult] = {}

    def _cart_session(self, buyer_id: str) -> CartSessionManager:
        if buyer_id not in self._sessions:
            self._sessions[buyer_id] = CartSessionManager(buyer_id)
        return self._sessions[buyer_id]

    def search_offers(
        self,
        query_text: str,
        *,
        market: str = "ALL",
        limit: int = 10,
        use_live_search: bool = False,
        extra_offers: list[dict[str, Any]] | None = None,
        now: datetime | None = None,
    ) -> FlowSearchResult:
        """자연어 요청을 구조화하고 모의 카탈로그(또는 라이브/주입 후보)에서 정규화된 후보를 반환한다."""
        ts = now or datetime.now(timezone.utc)
        parsed = parse_purchase_request(query_text, now=ts)
        notes: list[str] = [
            f"자연어 파싱: keyword='{parsed.keyword}', qty={parsed.requested_quantity}, "
            f"budget={parsed.budget_krw}, point_policy={parsed.point_policy.value}"
        ]

        raw_items: list[dict[str, Any]] = []
        source_mode = "mock_catalog"

        if extra_offers is not None:
            raw_items = list(extra_offers)
            source_mode = "provided"
            notes.append(f"외부 주입 검색 후보 {len(raw_items)}건 사용")
        elif use_live_search:
            if str(_API_DATA_PATH) not in sys.path:
                sys.path.insert(0, str(_API_DATA_PATH))
            try:
                import direct_shipping

                live = direct_shipping.search(market, parsed.keyword, limit=limit)
                raw_items = list(live.get("items", []))
                source_mode = "live_search"
                notes.append(f"라이브 검색({market}) 결과 {len(raw_items)}건 수집")
            except Exception as exc:
                notes.append(f"라이브 검색 실패로 모의 상점 폴백: {exc}")

        if not raw_items and extra_offers is None:
            catalog = builtin_mock_storefront_offers()
            q_tokens = {
                tok.lower()
                for tok in (parsed.keyword + " " + query_text).replace(",", " ").split()
                if len(tok) >= 2
            }
            mkt_upper = market.upper()
            matched: list[dict[str, Any]] = []
            for item in catalog:
                if mkt_upper != "ALL" and str(item.get("market", "")).upper() != mkt_upper:
                    continue
                haystack = " ".join(
                    [
                        str(item.get("title", "")),
                        str(item.get("seller", "")),
                        str(item.get("model_code", "")),
                        " ".join(item.get("keywords", [])),
                    ]
                ).lower()
                if not q_tokens or any(tok in haystack for tok in q_tokens):
                    matched.append(item)
            raw_items = matched or [
                it for it in catalog if mkt_upper == "ALL" or str(it.get("market", "")).upper() == mkt_upper
            ]
            if not matched:
                notes.append("키워드 정확 일치 없음 — 전체 모의 상점 카탈로그 후보 표시")

        summaries: list[FlowOfferSummary] = []
        for raw in raw_items:
            cand: CanonicalCandidate = offer_dict_to_canonical(
                raw,
                rates_payload=self.rates,
                requested_quantity=parsed.requested_quantity,
            )
            price = raw["price"] if isinstance(raw.get("price"), dict) else {}
            ship = raw["shipping"] if isinstance(raw.get("shipping"), dict) else {}
            summaries.append(
                FlowOfferSummary(
                    candidate_id=cand.candidate_id,
                    product_key=cand.product_key,
                    market=cand.market,
                    seller=cand.seller,
                    title=cand.title,
                    fulfillment_route=cand.fulfillment_route.value,
                    currency=str(price.get("currency") or "KRW").upper(),
                    item_amount=str(price.get("amount") or ""),
                    shipping_amount=str(ship["amount"]) if ship.get("amount") is not None else "",
                    known_subtotal_krw=search_subtotal_krw(cand),
                    verification_required=list(cand.verification_required),
                    raw_offer=raw,
                )
            )

        priority = PricePriority(parsed.keyword)
        summaries.sort(key=lambda s: priority.key(s.title, s.known_subtotal_krw, s.raw_offer.get("model_code") or ""))
        return FlowSearchResult(
            query_text=query_text,
            parsed_request=parsed,
            source_mode=source_mode,
            offers=summaries[:limit],
            debug_notes=notes,
        )

    def build_quote(
        self,
        *,
        buyer_id: str,
        offer: dict[str, Any],
        quantity: int = 1,
        postal_code: str = "04320",
        common_coupon_krw: int = 0,
        extra_coupon_krw: int = 0,
        extra_coupon_expired: bool = False,
        approved_points: int = 0,
        actual_points: int = 0,
        budget_krw: int | None = None,
        point_policy: PointPolicy = PointPolicy.PRESERVE,
        payment_route: str = "card",
        stablecoin_symbol: str | None = None,
        stablecoin_chain: str | None = None,
        held_stablecoin_balance: Decimal = Decimal("0"),
        topup_fee_bps: int = 50,
        network_gas_krw: int = 300,
        now: datetime | None = None,
    ) -> FlowQuoteResult:
        """
        선택된 검색 후보에 배송지 도서산간·해외 관부가세·쿠폰·포인트·스테이블코인 비용 최적화를 적용한 견적을 생성한다.
        """
        if not (len(postal_code) == 5 and postal_code.isdigit()):
            raise ValueError("한국 수령지 우편번호 5자리가 필요합니다.")
        if quantity < 1:
            raise ValueError("수량은 1 이상이어야 합니다.")

        ts = now or datetime.now(timezone.utc)
        cand = offer_dict_to_canonical(offer, rates_payload=self.rates, requested_quantity=quantity)
        fx_map = {q.base_currency.upper(): q.rate for q in cand.fx_rates}
        fx_map["KRW"] = Decimal("1")
        for alias, code in CURRENCY_ALIASES.items():
            if code in fx_map:
                fx_map.setdefault(alias, fx_map[code])

        price_obj = offer.get("price") or {}
        if not price_obj and offer.get("total_krw"):
            currency = "KRW"
            try:
                unit_dec = Decimal(str(offer["total_krw"]))
            except DecimalException as exc:
                raise ValueError("원화 금액을 확인할 수 없습니다.") from exc
        else:
            if search_subtotal_krw(cand) is None:
                raise ValueError("상품 가격이나 환율이 확인되지 않아 견적을 생성할 수 없습니다.")
            currency = str(price_obj["currency"]).strip().upper()
            unit_dec = Decimal(str(price_obj["amount"]))
        if not unit_dec.is_finite() or unit_dec <= 0:
            raise ValueError("가격이 확인되지 않은 상품은 견적을 생성할 수 없습니다.")

        fx_rate = fx_map[currency]
        item_subtotal_krw = int(round(unit_dec * Decimal(quantity) * fx_rate))

        ship_obj = offer.get("shipping") or {}
        if not isinstance(ship_obj, dict):
            raise ValueError("배송비 형식을 확인할 수 없습니다.")
        ship_cur = str(ship_obj.get("currency") or currency).strip().upper()
        try:
            ship_dec = Decimal(str(ship_obj.get("amount") or "0"))
        except DecimalException as exc:
            raise ValueError("배송비 금액을 확인할 수 없습니다.") from exc
        if not ship_dec.is_finite() or ship_dec < 0 or ship_cur not in fx_map:
            raise ValueError("배송비 또는 배송비 환율을 확인할 수 없습니다.")
        base_shipping_krw = int(round(ship_dec * fx_map[ship_cur]))

        # 스테이블코인 결제 레일 판별 (상품 통화가 USDC/USDT/EURC/JPYC 이거나, 명시적 스테이블코인 결제 선택 시)
        pm_lower = payment_route.strip().lower().replace("-", "_")
        route_token_hint = next(
            (sym for sym in ("USDC", "USDT", "EURC", "JPYC") if pm_lower.startswith(sym.lower())),
            None,
        )
        is_stablecoin_payment = (
            currency in STABLECOIN_SYMBOLS
            or pm_lower.startswith("stablecoin")
            or route_token_hint is not None
            or (stablecoin_symbol is not None and stablecoin_symbol.strip().upper() in STABLECOIN_SYMBOLS)
        )
        effective_sc_symbol: str | None = None
        effective_sc_chain: str | None = None
        if is_stablecoin_payment:
            if stablecoin_symbol and stablecoin_symbol.strip().upper() in STABLECOIN_SYMBOLS:
                effective_sc_symbol = stablecoin_symbol.strip().upper()
            elif currency in STABLECOIN_SYMBOLS:
                effective_sc_symbol = currency
            elif route_token_hint:
                effective_sc_symbol = route_token_hint
            else:
                effective_sc_symbol = "USDC"

            if stablecoin_chain:
                cand_chain = stablecoin_chain.strip().lower().replace("-", "_")
                effective_sc_chain = (
                    cand_chain
                    if (cand_chain, effective_sc_symbol) in STABLECOIN_CONTRACTS
                    else default_chain_for_token(effective_sc_symbol)
                )
            else:
                matched_chain = next(
                    (
                        ch
                        for ch in ("base_sepolia", "polygon", "ethereum", "base")
                        if ch in pm_lower and (ch, effective_sc_symbol) in STABLECOIN_CONTRACTS
                    ),
                    None,
                )
                effective_sc_chain = matched_chain or default_chain_for_token(effective_sc_symbol)
            payment_route = f"{effective_sc_symbol.lower()}_{effective_sc_chain}"

        remote_surcharge_krw = 0
        estimated_import_tax_krw = 0
        zone_label = "해외 직구 / 디지털"

        if cand.fulfillment_route == FulfillmentRoute.DOMESTIC:
            kr_eta = estimate_kr_domestic_shipping(
                postal_code=postal_code,
                base_shipping_krw=base_shipping_krw,
                now=ts,
            )
            remote_surcharge_krw = kr_eta.remote_area_surcharge_krw
            zone_label = kr_eta.zone_label
        elif str(offer.get("category") or "").lower() == "gift_card":
            zone_label = "디지털 이메일 발송 (관부가세·배송비 없음)"
        else:
            usd_rate = fx_map.get("USD", Decimal("1400"))
            goods_usd = (Decimal(item_subtotal_krw) / usd_rate).quantize(Decimal("0.01"))
            intl_ship_usd = (Decimal(base_shipping_krw) / usd_rate).quantize(Decimal("0.01"))
            tax = estimate_korean_import_tax(
                goods_and_local_usd=goods_usd,
                intl_shipping_usd=intl_ship_usd,
                usd_to_krw=usd_rate,
                dispatch_country=cand.dispatch_country or cand.market or "US",
                category=str(offer.get("category") or "general"),
            )
            estimated_import_tax_krw = tax.total_import_tax_krw
            zone_label = f"해외직구({cand.dispatch_country or cand.market})" + (
                " · 면세 추정" if tax.is_duty_free else f" · 관부가세 약 {estimated_import_tax_krw:,}원"
            )

        total_shipping_krw = base_shipping_krw + remote_surcharge_krw
        coupons: list[Coupon] = []
        if common_coupon_krw > 0:
            coupons.append(
                Coupon(
                    coupon_id="common-coupon",
                    name=f"공통 쿠폰 {common_coupon_krw:,}원",
                    kind=CouponKind.UNIVERSAL,
                    flat_discount_krw=common_coupon_krw,
                    apply_order=1,
                )
            )
        if extra_coupon_krw > 0:
            from datetime import timedelta

            coupons.append(
                Coupon(
                    coupon_id="extra-coupon",
                    name=f"추가 쿠폰 {extra_coupon_krw:,}원",
                    kind=CouponKind.ADDITIONAL,
                    flat_discount_krw=extra_coupon_krw,
                    apply_order=2,
                    exclusive_with_points=True,
                    valid_until=(ts - timedelta(minutes=1)) if extra_coupon_expired else None,
                )
            )

        pay_opt = optimize_payment_paths(
            item_subtotal_krw=item_subtotal_krw,
            shipping_krw=total_shipping_krw,
            payment_methods=[PaymentMethodSpec(method_id=payment_route, name=f"{payment_route} 결제")],
            coupons=coupons,
            points=PointAccountState(
                approved_limit_points=approved_points,
                actual_available_points=actual_points,
            ),
            budget_krw=budget_krw,
            point_policy=point_policy,
            now=ts,
        )

        chosen = pay_opt.selected or (pay_opt.eligible_paths[0] if pay_opt.eligible_paths else None)
        if chosen is not None:
            final_cash_krw = chosen.cash_now_krw
            final_points = chosen.points_used_krw
        else:
            final_cash_krw = item_subtotal_krw + total_shipping_krw
            final_points = 0

        stablecoin_debug: dict[str, Any] | None = None
        if effective_sc_symbol is not None and effective_sc_chain is not None:
            sc_meta = (self.rates.get("stablecoins") or {}).get(effective_sc_symbol) or {}
            peg_cur = str(sc_meta.get("peg_currency") or "USD").upper()
            sc_rate = fx_map.get(effective_sc_symbol, fx_map.get(peg_cur, Decimal("1400")))
            fiat_peg_rate = fx_map.get(peg_cur, sc_rate)

            if (
                currency == effective_sc_symbol
                and ship_cur == effective_sc_symbol
                and final_cash_krw == (item_subtotal_krw + total_shipping_krw)
            ):
                token_amount = unit_dec * Decimal(quantity) + ship_dec
            else:
                q_fmt = Decimal("1") if effective_sc_symbol == "JPYC" else Decimal("0.01")
                token_amount = (Decimal(final_cash_krw) / sc_rate).quantize(q_fmt)

            comparisons = compare_overseas_payment_paths(
                foreign_amount=token_amount,
                foreign_currency=peg_cur,
                fiat_krw_per_unit=fiat_peg_rate,
                stablecoin_symbol=effective_sc_symbol,
                stablecoin_krw_per_unit=sc_rate,
                held_stablecoin_balance=held_stablecoin_balance,
                topup_fee_bps=topup_fee_bps,
                network_name=effective_sc_chain,
                network_gas_krw=network_gas_krw,
                merchant_supports_stablecoin=True,
            )
            sc_path = next((p for p in comparisons if p.method == "stablecoin_direct"), None)
            if sc_path is not None and sc_path.total_krw is not None:
                final_cash_krw = sc_path.total_krw

            currency = effective_sc_symbol
            final_minor = to_minor_units(token_amount, effective_sc_symbol)
            spec = STABLECOIN_CONTRACTS[(effective_sc_chain, effective_sc_symbol)]
            expected_raw = order_minor_to_onchain_raw(final_minor, effective_sc_symbol, effective_sc_chain)
            stablecoin_debug = {
                "token_symbol": effective_sc_symbol,
                "peg_currency": peg_cur,
                "chain": effective_sc_chain,
                "chain_id": spec.chain_id,
                "contract_address": spec.contract_address,
                "onchain_decimals": spec.decimals,
                "required_confirmations": spec.default_min_confirmations,
                "token_amount": str(token_amount),
                "order_amount_minor": final_minor,
                "expected_onchain_raw": str(expected_raw),
                "held_stablecoin_balance": str(held_stablecoin_balance),
                "topup_fee_bps": topup_fee_bps,
                "network_gas_krw": network_gas_krw,
                "comparison_paths": [p.model_dump(mode="json") for p in comparisons],
            }
        elif currency == "KRW":
            final_minor = final_cash_krw
        else:
            net_foreign = (Decimal(final_cash_krw) / fx_rate).quantize(Decimal("0.01"))
            final_minor = to_minor_units(net_foreign, currency)

        quote_id = f"qt_{uuid4().hex[:10]}"
        binding = QuoteBinding(
            product_key=cand.product_key,
            variant_id=str(offer.get("model_code") or "default"),
            quantity=quantity,
            destination_postal_code=postal_code,
        )
        self._cart_session(buyer_id).upsert_quote(
            quote_id=quote_id,
            binding=binding,
            total_krw=final_cash_krw,
            now=ts,
        )

        debug_breakdown: dict[str, Any] = {
            "fx_rate_krw": str(fx_rate),
            "quote_binding": binding.model_dump(mode="json"),
            "eligible_path_count": len(pay_opt.eligible_paths),
            "rejected_path_count": len(pay_opt.rejected_paths),
        }
        if stablecoin_debug is not None:
            debug_breakdown["stablecoin"] = stablecoin_debug

        quote = FlowQuoteResult(
            quote_id=quote_id,
            buyer_id=buyer_id,
            candidate_id=cand.candidate_id,
            product_key=cand.product_key,
            market=cand.market,
            seller=cand.seller,
            title=cand.title,
            quantity=quantity,
            postal_code=postal_code,
            zone_label=zone_label,
            currency=currency,
            fulfillment_route=cand.fulfillment_route.value,
            item_subtotal_krw=item_subtotal_krw,
            base_shipping_krw=base_shipping_krw,
            remote_surcharge_krw=remote_surcharge_krw,
            estimated_import_tax_krw=estimated_import_tax_krw,
            payment_route=payment_route,
            final_cash_krw=final_cash_krw,
            final_points_used_krw=final_points,
            final_amount_minor=final_minor,
            needs_user_decision=pay_opt.needs_user_decision,
            decision_prompt=pay_opt.decision_prompt,
            payment_optimization=pay_opt,
            verification_required=list(cand.verification_required),
            debug_breakdown=debug_breakdown,
        )
        self._quotes[quote_id] = quote
        return quote

    def create_order_from_quote(
        self,
        *,
        buyer_id: str,
        quote: FlowQuoteResult,
        is_affiliated: bool = True,
        commission_bps: int = 300,
    ) -> OrderDetailSummary:
        """확정된 견적으로 PENDING_APPROVAL 상태 주문을 생성한다(승인 발급과 분리)."""
        order = self.engine.create_order(
            buyer_id=buyer_id,
            quote_id=quote.quote_id,
            product_key=quote.product_key,
            title=quote.title,
            seller=quote.seller,
            amount_minor=quote.final_amount_minor,
            total_krw=quote.final_cash_krw,
            currency=quote.currency,
            quantity=quote.quantity,
            points_used_krw=quote.final_points_used_krw,
            payment_route=quote.payment_route,
            is_affiliated=is_affiliated,
            commission_bps=commission_bps,
        )
        return self.engine.get_order_detail(buyer_id, order.order_id)

    def issue_approval(
        self,
        *,
        buyer_id: str,
        order_id: str,
        max_krw_limit: int | None = None,
        max_points_limit: int | None = None,
        ttl_seconds: int = 300,
        now: datetime | None = None,
    ) -> ApprovalIssuance:
        order = self.engine.get_order(buyer_id, order_id)
        krw_limit = order.total_krw if max_krw_limit is None else max_krw_limit
        pts_limit = order.points_used_krw if max_points_limit is None else max_points_limit
        return self.engine.issue_one_time_approval(
            buyer_id=buyer_id,
            order_id=order_id,
            max_krw_limit=krw_limit,
            max_points_limit=pts_limit,
            ttl_seconds=ttl_seconds,
            now=now,
        )

    def revoke_approval(self, *, buyer_id: str, approval_id: str) -> bool:
        return self.engine.revoke_approval(buyer_id=buyer_id, approval_id=approval_id)

    def cancel_order(self, *, buyer_id: str, order_id: str, reason: str = "사용자 요청 취소") -> OrderDetailSummary:
        self.engine.cancel_order(buyer_id=buyer_id, order_id=order_id, reason=reason)
        return self.engine.get_order_detail(buyer_id, order_id)

    def execute_mock_payment(
        self,
        *,
        buyer_id: str,
        order_id: str,
        raw_token: str,
        live_total_krw: int | None = None,
        live_amount_minor: int | None = None,
        live_points_used_krw: int | None = None,
        in_stock: bool = True,
        coupon_valid: bool = True,
        shipping_verified: bool = True,
        delivery_on_time: bool = True,
        actual_point_balance: int | None = None,
        pg_behavior: str = "approve",
        stablecoin_chain: str | None = None,
        simulate_post_payment_order_failure: bool = False,
        now: datetime | None = None,
    ) -> FlowPaymentDebugResult:
        """가상 PG·온체인 동작(정상/거절/지연/3DS·지갑서명/컨펌대기/revert/소액입금)을 지정해 결제를 실행한다."""
        order = self.engine.get_order(buyer_id, order_id)
        total_krw = order.total_krw if live_total_krw is None else live_total_krw
        if live_amount_minor is not None:
            amount_minor = live_amount_minor
        elif order.currency == "KRW":
            amount_minor = total_krw
        else:
            amount_minor = order.amount_minor
        points_used = order.points_used_krw if live_points_used_krw is None else live_points_used_krw

        prev_behavior = self.pg.next_behavior
        prev_chain = getattr(self.pg, "next_chain", None)
        self.pg.next_behavior = pg_behavior
        if stablecoin_chain is not None and hasattr(self.pg, "next_chain"):
            self.pg.next_chain = stablecoin_chain
        try:
            outcome = self.engine.execute_approved_payment(
                buyer_id=buyer_id,
                order_id=order_id,
                raw_token=raw_token,
                live_quote=LiveQuoteCheck(
                    current_amount_minor=amount_minor,
                    current_total_krw=total_krw,
                    current_points_used_krw=points_used,
                    currency=order.currency,
                    in_stock=in_stock,
                    coupon_valid=coupon_valid,
                    shipping_verified=shipping_verified,
                    delivery_on_time=delivery_on_time,
                    actual_point_balance=actual_point_balance,
                ),
                pg=self.pg,
                simulate_post_payment_order_failure=simulate_post_payment_order_failure,
                now=now,
            )
        finally:
            self.pg.next_behavior = prev_behavior
            if hasattr(self.pg, "next_chain"):
                self.pg.next_chain = prev_chain

        return FlowPaymentDebugResult(
            outcome=outcome,
            order_detail=self.engine.get_order_detail(buyer_id, order_id),
            pg_debug_trace=self.pg.get_debug_trace(),
        )

    def advance_chain_blocks(self, chain: str, blocks: int = 5) -> dict[str, Any]:
        """가상 EVM 체인 블록을 전진시켜 스테이블코인 컨펌 대기를 해소한다."""
        if not hasattr(self.pg, "advance_blocks"):
            raise RuntimeError("현재 PG 어댑터는 가상 온체인 블록 전진을 지원하지 않습니다.")
        new_height = self.pg.advance_blocks(chain, blocks=blocks)
        return {
            "chain": chain.strip().lower().replace("-", "_"),
            "advanced_blocks": max(1, int(blocks)),
            "latest_block_number": new_height,
            "block_numbers": dict(getattr(self.pg, "block_numbers", {})),
        }

    def get_onchain_receipts(
        self,
        *,
        order_id: str | None = None,
        tx_hash: str | None = None,
    ) -> list[dict[str, Any]]:
        if not hasattr(self.pg, "get_onchain_records"):
            return []
        return self.pg.get_onchain_records(order_id=order_id, tx_hash=tx_hash)

    def reconcile_payment(
        self,
        *,
        buyer_id: str,
        order_id: str,
        attempt_id: str | None = None,
        advance_blocks: int = 0,
        chain: str | None = None,
    ) -> FlowPaymentDebugResult:
        detail = self.engine.get_order_detail(buyer_id, order_id)
        target_attempt = attempt_id
        if target_attempt is None:
            pending = [a for a in detail.payment_attempts if a["status"] == "RESULT_PENDING"]
            if not pending:
                raise ValueError("대조할 RESULT_PENDING 결제 시도가 없습니다.")
            target_attempt = str(pending[-1]["attempt_id"])

        if advance_blocks > 0 and hasattr(self.pg, "advance_blocks"):
            target_chain = chain
            if target_chain is None:
                recs = self.get_onchain_receipts(order_id=order_id)
                if recs:
                    target_chain = str(recs[-1]["chain"])
                elif detail.currency.upper() in STABLECOIN_SYMBOLS:
                    target_chain = default_chain_for_token(detail.currency)
            if target_chain:
                self.pg.advance_blocks(target_chain, blocks=advance_blocks)

        outcome = self.engine.reconcile_pending_payment(
            buyer_id=buyer_id,
            attempt_id=target_attempt,
            pg=self.pg,
        )
        return FlowPaymentDebugResult(
            outcome=outcome,
            order_detail=self.engine.get_order_detail(buyer_id, order_id),
            pg_debug_trace=self.pg.get_debug_trace(),
        )

    def complete_additional_auth(
        self,
        *,
        buyer_id: str,
        order_id: str,
        attempt_id: str | None = None,
        approve: bool = True,
    ) -> FlowPaymentDebugResult:
        detail = self.engine.get_order_detail(buyer_id, order_id)
        target_attempt = attempt_id
        if target_attempt is None:
            waiting = [a for a in detail.payment_attempts if a["status"] == "ADDITIONAL_AUTH_REQUIRED"]
            if not waiting:
                raise ValueError("추가 인증 대기 중인 결제 시도가 없습니다.")
            target_attempt = str(waiting[-1]["attempt_id"])
        outcome = self.engine.complete_additional_auth(
            buyer_id=buyer_id,
            order_id=order_id,
            attempt_id=target_attempt,
            pg=self.pg,
            approve=approve,
        )
        return FlowPaymentDebugResult(
            outcome=outcome,
            order_detail=self.engine.get_order_detail(buyer_id, order_id),
            pg_debug_trace=self.pg.get_debug_trace(),
        )

    def deliver_mock_webhook(
        self,
        *,
        order_id: str,
        event_id: str,
        tx_id: str,
        event_type: str = "PAYMENT_SUCCEEDED",
    ) -> WebhookOutcome:
        return self.engine.process_payment_webhook(
            provider=self.pg.provider_name,
            event_id=event_id,
            order_id=order_id,
            tx_id=tx_id,
            event_type=event_type,
        )

    def refund_order(
        self,
        *,
        buyer_id: str,
        order_id: str,
        amount_minor: int | None = None,
        reason: str = "사용자 환불 요청",
        pg_refund_behavior: str = "succeed",
        idempotency_key: str | None = None,
    ) -> FlowRefundDebugResult:
        detail_before = self.engine.get_order_detail(buyer_id, order_id)
        refund_amt = detail_before.remaining_refundable_minor if amount_minor is None else amount_minor
        prev_rf = self.pg.next_refund_behavior
        self.pg.next_refund_behavior = pg_refund_behavior
        try:
            rf = self.engine.request_refund(
                buyer_id=buyer_id,
                order_id=order_id,
                amount_minor=refund_amt,
                reason=reason,
                pg=self.pg,
                idempotency_key=idempotency_key,
            )
        finally:
            self.pg.next_refund_behavior = prev_rf

        return FlowRefundDebugResult(
            refund_id=rf.refund_id,
            order_id=rf.order_id,
            amount_minor=rf.amount_minor,
            currency=rf.currency,
            is_partial=rf.is_partial,
            status=rf.status,
            order_detail=self.engine.get_order_detail(buyer_id, order_id),
            settlement=generate_settlement_report(self.db),
            pg_debug_trace=self.pg.get_debug_trace(),
        )

    def get_debug_snapshot(self, buyer_id: str, order_id: str) -> dict[str, Any]:
        return {
            "order_detail": self.engine.get_order_detail(buyer_id, order_id).model_dump(mode="json"),
            "pg_debug_trace": self.pg.get_debug_trace(),
            "onchain_receipts": self.get_onchain_receipts(order_id=order_id),
            "chain_block_numbers": dict(getattr(self.pg, "block_numbers", {})),
            "settlement": generate_settlement_report(self.db).model_dump(mode="json"),
        }
