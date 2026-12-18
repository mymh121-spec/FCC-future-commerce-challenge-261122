"""FCC 261122 FastAPI REST 백엔드 서버.

UI(Streamlit)·외부 에이전트와 핵심 서버 로직(승인·견적·결제·통관·합배송)의 경계를 분리한다.
실행: uvicorn fcc_commerce.api_server:app --host 127.0.0.1 --port 8000
"""

from __future__ import annotations

import base64
import json
import time
from datetime import datetime
from decimal import Decimal
from typing import Any

from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import PlainTextResponse, StreamingResponse
from pydantic import BaseModel, Field

from fcc_commerce import __version__
from fcc_commerce.api_security import (
    JwtRevocationStore,
    RuntimeServerConfig,
    TokenBucketRateLimiter,
    issue_buyer_jwt,
    verify_api_key,
    verify_buyer_jwt,
)
from fcc_commerce.benchmark_perf import run_performance_benchmark
from fcc_commerce.bias_benchmark import run_framing_bias_benchmark
from fcc_commerce.browser_verifier import extract_structured_offer_from_html
from fcc_commerce.bundle_optimizer import (
    BundleItemNeed,
    SellerItemOffer,
    SellerShippingProfile,
    optimize_multi_seller_bundle,
)
from fcc_commerce.card_benefits import (
    UserCardContext,
    builtin_korean_card_rules,
    evaluate_card_benefit,
    extract_card_rules_from_pdf,
)
from fcc_commerce.card_catalog_loader import audit_reference_catalogs
from fcc_commerce.carrier_tracking import build_unified_shipment_timeline
from fcc_commerce.checkout_pipeline import run_full_lifecycle_demo
from fcc_commerce.circuit_breaker import DEFAULT_CIRCUIT_BREAKERS
from fcc_commerce.cross_border import (
    ConsolidationParcel,
    compare_consolidation,
    compare_cross_border_routes,
    compare_overseas_payment_paths,
    estimate_korean_import_tax,
)
from fcc_commerce.customs_unipass import parse_unipass_cargo_xml
from fcc_commerce.evalops_hallucination import render_evalops_markdown, run_hallucination_evalops_suite
from fcc_commerce.feed_ingestor import ingest_merchant_csv_feed
from fcc_commerce.kms_provider import run_kms_rotation_demo
from fcc_commerce.kr_shipping_rules import estimate_kr_domestic_shipping
from fcc_commerce.llm_bias_eval import render_multi_model_markdown, run_multi_model_bias_suite
from fcc_commerce.models import (
    CanonicalCandidate,
    MarketComparisonEngine,
    PointPolicy,
    PurchaseConstraints,
)
from fcc_commerce.multimodal_intake import parse_receipt_or_label_text
from fcc_commerce.nl_parser import parse_purchase_request
from fcc_commerce.observability import (
    DEFAULT_METRICS,
    MetricsRegistry,
    new_request_id,
    render_prometheus_metrics,
)
from fcc_commerce.onchain_verifier import verify_onchain_receipt
from fcc_commerce.order_engine import LiveQuoteCheck, OrderWorkflowEngine
from fcc_commerce.payment_optimizer import (
    Coupon,
    PaymentMethodSpec,
    PointAccountState,
    optimize_payment_paths,
)
from fcc_commerce.pg_adapters import MockPaymentGateway, MultiRailMockGateway
from fcc_commerce.pii_guard import analyze_pii_entities, redact_sensitive_text
from fcc_commerce.price_watcher import PriceWatchEngine
from fcc_commerce.product_matcher import MatchableItem, cluster_cross_market_items
from fcc_commerce.purchase_flow import UnifiedPurchaseFlowService
from fcc_commerce.repository import CommerceDatabase
from fcc_commerce.scenario_runner import run_all_compliance_scenarios
from fcc_commerce.scheduler import DurableCommerceScheduler
from fcc_commerce.semantic_search import HybridSearchIndex, SearchableCatalogItem
from fcc_commerce.settlement import export_settlement_csv, generate_settlement_report
from fcc_commerce.sqlite_migrations import check_database_health
from fcc_commerce.unit_normalizer import normalize_product_spec
from fcc_commerce.voice_stt import normalize_korean_voice_transcript
from fcc_commerce.webhook_security import verify_webhook_signature


class ParseRequestBody(BaseModel):
    text: str
    now: datetime | None = None


class PiiAnalyzeBody(BaseModel):
    text: str
    strict_luhn: bool = True


class OnchainVerifyBody(BaseModel):
    receipt: dict[str, Any] | None = None
    chain: str = "base_sepolia"
    token_symbol: str = "USDC"
    expected_recipient: str
    expected_amount_raw: int
    latest_block_number: int | None = None
    expected_sender: str | None = None
    min_confirmations: int | None = None


class HtmlExtractBody(BaseModel):
    html: str
    page_url: str
    market: str = "KR"
    seller: str | None = None


class VoiceNormalizeBody(BaseModel):
    raw_text: str


class ScheduleJobBody(BaseModel):
    job_type: str
    buyer_id: str
    target_ref: str
    run_at: datetime
    payload: dict[str, Any] = Field(default_factory=dict)
    max_attempts: int = 3


class AuthTokenBody(BaseModel):
    buyer_id: str
    scopes: list[str] = Field(default_factory=lambda: ["read", "trade"])
    ttl_seconds: int = 3600


class BundleOptimizeBody(BaseModel):
    items: list[BundleItemNeed]
    sellers: list[SellerShippingProfile]
    offers: list[SellerItemOffer]
    max_arrival_days: int | None = None


class HybridSearchBody(BaseModel):
    query: str
    catalog: list[SearchableCatalogItem]
    top_k: int = 10
    alpha: float = 0.55


class MultimodalIntakeBody(BaseModel):
    ocr_text: str
    source_hint: str = "ocr_text"


class TrackingTimelineBody(BaseModel):
    order_id: str
    intl_tracking_no: str | None = None
    intl_carrier: str | None = None
    intl_events: list[dict[str, str]] = Field(default_factory=list)
    unipass_xml: str | None = None
    kr_tracking_no: str | None = None
    kr_carrier: str | None = None
    kr_events: list[dict[str, str]] = Field(default_factory=list)


class SpecNormalizeBody(BaseModel):
    title: str
    requested_quantity: int = 1


class CompareBody(BaseModel):
    candidates: list[CanonicalCandidate]
    constraints: PurchaseConstraints = Field(default_factory=PurchaseConstraints)


class PaymentOptimizeBody(BaseModel):
    item_subtotal_krw: int
    shipping_krw: int = 0
    payment_methods: list[PaymentMethodSpec]
    coupons: list[Coupon] = Field(default_factory=list)
    points: PointAccountState = Field(default_factory=PointAccountState)
    budget_krw: int | None = None
    point_policy: PointPolicy = PointPolicy.UNSPECIFIED


class CardBenefitBody(BaseModel):
    user: UserCardContext
    merchant: str
    cart_payable_krw: int


class CustomsEstimateBody(BaseModel):
    goods_and_local_usd: Decimal
    intl_shipping_usd: Decimal = Decimal("0")
    usd_to_krw: Decimal
    dispatch_country: str = "US"
    category: str = "general"
    fta_origin_verified: bool = False


class CrossBorderRoutesBody(BaseModel):
    product_key: str
    title: str
    seller: str
    product_url: str = "https://example.test/item"
    item_price_usd: Decimal
    weight_kg: Decimal
    usd_to_krw: Decimal
    category: str = "general"
    direct_shipping_usd: Decimal | None = None
    direct_transit_days: tuple[int, int] | None = None
    rejected_forwarder_ids: list[str] = Field(default_factory=list)


class ConsolidationBody(BaseModel):
    parcels: list[ConsolidationParcel]
    forwarder_id: str = "us-or-taxfree"
    usd_to_krw: Decimal


class OverseasPaymentBody(BaseModel):
    foreign_amount: Decimal
    foreign_currency: str = "USD"
    fiat_krw_per_unit: Decimal | None = None
    card_fx_markup_bps: int = 120
    stablecoin_symbol: str | None = "USDC"
    stablecoin_krw_per_unit: Decimal | None = None
    held_stablecoin_balance: Decimal = Decimal("0")
    topup_fee_bps: int = 50
    network_name: str = "Base"
    network_gas_krw: int | None = 50


class UnipassXmlBody(BaseModel):
    xml_text: str


class CreateOrderBody(BaseModel):
    buyer_id: str
    quote_id: str
    product_key: str
    title: str
    seller: str
    amount_minor: int
    total_krw: int
    payment_route: str = "card"
    currency: str = "KRW"
    quantity: int = 1
    points_used_krw: int = 0
    is_affiliated: bool = False
    commission_bps: int = 0


class IssueApprovalBody(BaseModel):
    buyer_id: str
    max_krw_limit: int
    max_points_limit: int = 0
    ttl_seconds: int = 300


class ExecutePaymentBody(BaseModel):
    buyer_id: str
    raw_token: str
    live_quote: LiveQuoteCheck
    pg_behavior: str = "approve"
    stablecoin_chain: str | None = None
    simulate_post_payment_order_failure: bool = False


class CancelOrderBody(BaseModel):
    buyer_id: str
    reason: str = "사용자 요청 취소"


class CompleteAuthBody(BaseModel):
    buyer_id: str
    attempt_id: str | None = None
    approve: bool = True


class FlowSearchBody(BaseModel):
    query: str
    market: str = "ALL"
    limit: int = 10
    use_live_search: bool = False


class FlowQuoteBody(BaseModel):
    buyer_id: str
    offer: dict[str, Any]
    quantity: int = 1
    postal_code: str = "04320"
    common_coupon_krw: int = 0
    extra_coupon_krw: int = 0
    extra_coupon_expired: bool = False
    approved_points: int = 0
    actual_points: int = 0
    budget_krw: int | None = None
    point_policy: PointPolicy = PointPolicy.PRESERVE
    payment_route: str = "card"
    stablecoin_symbol: str | None = None
    stablecoin_chain: str | None = None
    held_stablecoin_balance: Decimal = Decimal("0")
    topup_fee_bps: int = 50
    network_gas_krw: int = 300


class AdvanceBlocksBody(BaseModel):
    chain: str = "base_sepolia"
    blocks: int = Field(default=5, ge=1, le=1000)


class WebhookBody(BaseModel):
    event_id: str
    order_id: str
    tx_id: str
    event_type: str = "PAYMENT_SUCCEEDED"
    payload: dict[str, Any] = Field(default_factory=dict)


class CreateRecurringBody(BaseModel):
    buyer_id: str
    product_key: str
    title: str
    seller: str
    max_krw_per_cycle: int
    interval_days: int = 30


class RecurringActionBody(BaseModel):
    buyer_id: str
    expected_version: int = 1


class FeedIngestBody(BaseModel):
    csv_text: str
    seller_id: str
    seller_name: str
    cart_verified_prices_krw: dict[str, int] = Field(default_factory=dict)


class PdfParseBody(BaseModel):
    pdf_base64: str


class PiiRedactBody(BaseModel):
    text: str


class PriceAlertBody(BaseModel):
    buyer_id: str
    product_key: str
    title: str
    target_krw: int
    max_arrival_days: int | None = None


class PriceObservationBody(BaseModel):
    product_key: str
    title: str
    seller: str
    total_krw: int
    market: str = "KR"
    arrival_days: int | None = None


class RefundBody(BaseModel):
    buyer_id: str
    amount_minor: int | None = None
    reason: str = "구매자 요청 환불"
    idempotency_key: str | None = None
    pg_refund_behavior: str = "succeed"


class ReconcileBody(BaseModel):
    buyer_id: str
    attempt_id: str | None = None
    advance_blocks: int = 0
    chain: str | None = None


class ProductMatchBody(BaseModel):
    candidates: list[MatchableItem]


class KrShippingEstimateBody(BaseModel):
    postal_code: str
    base_shipping_krw: int = 3000
    free_shipping_threshold_krw: int | None = None
    item_subtotal_krw: int = 0
    cutoff_kst: str = "15:00"


class _ObservabilityAsgiMiddleware:
    """Zero-overhead pure ASGI middleware attaching X-Request-ID / X-Response-Time-Ms and recording metrics."""

    def __init__(self, app, metrics: MetricsRegistry):
        self.app = app
        self.metrics = metrics

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        req_id = ""
        for k, v in scope.get("headers") or ():
            if k.lower() == b"x-request-id":
                req_id = v.decode("latin-1")
                break
        if not req_id:
            req_id = new_request_id()

        t0 = time.perf_counter()
        status_code = 500
        had_err = False

        async def send_with_headers(message):
            nonlocal status_code, had_err
            if message.get("type") == "http.response.start":
                status_code = int(message.get("status", 200))
                had_err = status_code >= 500
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                headers = list(message.get("headers") or ())
                headers.append((b"x-request-id", req_id.encode("ascii")))
                headers.append((b"x-response-time-ms", f"{elapsed_ms:.2f}".encode("ascii")))
                message = {**message, "headers": headers}
            await send(message)

        try:
            await self.app(scope, receive, send_with_headers)
        except Exception:
            had_err = True
            raise
        finally:
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            op = f"{scope.get('method', 'HTTP')} {scope.get('path', '/')}"
            self.metrics.record(op, elapsed_ms, error=had_err)


class _RateLimitAsgiMiddleware:
    """Pure ASGI 토큰 버킷 속도 제한 미들웨어 (429 + Retry-After)."""

    def __init__(self, app, limiter: TokenBucketRateLimiter):
        self.app = app
        self.limiter = limiter

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http" or scope.get("path") in ("/health", "/metrics"):
            await self.app(scope, receive, send)
            return
        client = scope.get("client") or ("unknown", 0)
        key = f"{client[0]}:{scope.get('path', '/')}"
        allowed, retry_after = self.limiter.check_and_consume(key)
        if not allowed:
            body = json.dumps(
                {"detail": "요청 한도를 초과했습니다. 잠시 후 다시 시도하세요.", "retry_after_sec": retry_after},
                ensure_ascii=False,
            ).encode("utf-8")
            await send(
                {
                    "type": "http.response.start",
                    "status": 429,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"retry-after", str(max(1, int(retry_after + 0.99))).encode("ascii")),
                        (b"content-length", str(len(body)).encode("ascii")),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": body, "more_body": False})
            return
        await self.app(scope, receive, send)


def create_app(
    db_url: str = ":memory:",
    *,
    webhook_secret: str | None = None,
    jwt_secret: str | None = None,
    api_key: str | None = None,
    cors_origins: list[str] | None = None,
    rate_limit_per_min: float | None = None,
    rate_limit_burst: float | None = None,
) -> FastAPI:
    app = FastAPI(
        title="FCC 261122 Future Commerce Agent API",
        version=__version__,
        description="구매 요청 파싱·국내/국외 공통 비교·결제 경로 최적화·관부가세·일회성 승인·멱등성 주문 API",
    )
    db = CommerceDatabase(db_url)
    engine = OrderWorkflowEngine(db)
    watcher = PriceWatchEngine(db)
    comparator = MarketComparisonEngine()
    pg = MultiRailMockGateway()
    flow = UnifiedPurchaseFlowService(db, pg=pg)
    metrics = MetricsRegistry()

    app.state.db = db
    app.state.engine = engine
    app.state.watcher = watcher
    app.state.pg = pg
    app.state.flow = flow
    app.state.metrics = metrics
    revocation_store = JwtRevocationStore()
    app.state.revocation_store = revocation_store
    if cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=cors_origins,
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
        )
    if rate_limit_per_min is not None:
        limiter = TokenBucketRateLimiter(rate_per_minute=rate_limit_per_min, burst=rate_limit_burst)
        app.state.rate_limiter = limiter
        app.add_middleware(_RateLimitAsgiMiddleware, limiter=limiter)
    app.add_middleware(_ObservabilityAsgiMiddleware, metrics=metrics)

    def _enforce_trade_auth(
        buyer_id: str | None,
        authorization: str | None,
        x_api_key: str | None,
        *,
        scope: str = "trade",
    ) -> None:
        if api_key is not None and not verify_api_key(x_api_key, api_key):
            raise HTTPException(status_code=401, detail="유효한 X-API-Key 헤더가 필요합니다.")
        if jwt_secret is not None:
            if not authorization or not authorization.lower().startswith("bearer "):
                raise HTTPException(status_code=401, detail="Bearer JWT 인증 헤더가 필요합니다.")
            token = authorization.split(" ", 1)[1].strip()
            try:
                verify_buyer_jwt(
                    token,
                    secret=jwt_secret,
                    required_scope=scope,
                    expected_buyer_id=buyer_id,
                    revocation_store=revocation_store,
                )
            except PermissionError as exc:
                msg = str(exc)
                status = 403 if "소유자" in msg or "스코프" in msg else 401
                raise HTTPException(status_code=status, detail=msg) from exc

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok", "version": __version__, "db_dialect": db.dialect_name}

    @app.get("/metrics", response_class=PlainTextResponse)
    def prometheus_metrics() -> str:
        return render_prometheus_metrics(metrics, DEFAULT_CIRCUIT_BREAKERS)

    @app.get("/api/v1/circuit-breakers")
    def api_circuit_breakers() -> dict[str, Any]:
        return {"breakers": [b.model_dump(mode="json") for b in DEFAULT_CIRCUIT_BREAKERS.snapshots()]}

    @app.post("/api/v1/auth/token")
    def api_issue_jwt(
        body: AuthTokenBody,
        x_api_key: str | None = Header(default=None),
    ) -> dict[str, Any]:
        if jwt_secret is None:
            raise HTTPException(status_code=400, detail="서버에 FCC_JWT_SECRET이 설정되어 있지 않습니다.")
        if api_key is not None and not verify_api_key(x_api_key, api_key):
            raise HTTPException(status_code=401, detail="토큰 발급에는 유효한 X-API-Key가 필요합니다.")
        token = issue_buyer_jwt(
            body.buyer_id,
            secret=jwt_secret,
            scopes=tuple(body.scopes),
            ttl_seconds=body.ttl_seconds,
        )
        return {"access_token": token, "token_type": "bearer", "buyer_id": body.buyer_id}

    @app.post("/api/v1/auth/logout")
    def api_logout_jwt(
        authorization: str | None = Header(default=None),
        x_api_key: str | None = Header(default=None),
    ) -> dict[str, Any]:
        if jwt_secret is None:
            raise HTTPException(status_code=400, detail="서버에 FCC_JWT_SECRET이 설정되어 있지 않습니다.")
        if api_key is not None and not verify_api_key(x_api_key, api_key):
            raise HTTPException(status_code=401, detail="유효한 X-API-Key 헤더가 필요합니다.")
        if not authorization or not authorization.lower().startswith("bearer "):
            raise HTTPException(status_code=401, detail="로그아웃할 Bearer JWT가 필요합니다.")
        token = authorization.split(" ", 1)[1].strip()
        try:
            claims = verify_buyer_jwt(token, secret=jwt_secret, revocation_store=revocation_store)
        except PermissionError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc
        revocation_store.revoke(claims.jti, claims.exp)
        return {"revoked": True, "buyer_id": claims.sub, "jti": claims.jti}

    @app.get("/api/v1/db/health")
    def api_db_health() -> dict[str, Any]:
        return check_database_health(db).model_dump(mode="json")

    @app.get("/api/v1/catalogs/audit")
    def api_catalog_audit() -> dict[str, Any]:
        return audit_reference_catalogs().model_dump(mode="json")

    @app.post("/api/v1/shipping/kr-estimate")
    def api_kr_shipping(body: KrShippingEstimateBody) -> dict[str, Any]:
        try:
            return estimate_kr_domestic_shipping(**body.model_dump()).model_dump(mode="json")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/v1/checkout/lifecycle-demo")
    def api_lifecycle_demo() -> dict[str, Any]:
        return run_full_lifecycle_demo().model_dump(mode="json")

    @app.get("/api/v1/metrics")
    def api_metrics() -> dict[str, Any]:
        return {
            "http": metrics.snapshot().model_dump(mode="json"),
            "engine": DEFAULT_METRICS.snapshot().model_dump(mode="json"),
        }

    @app.get("/api/v1/settlement/summary")
    def api_settlement_summary(
        data_refresh_cost_krw: int = Query(default=0, ge=0),
        ops_cost_krw: int = Query(default=0, ge=0),
    ) -> dict[str, Any]:
        rep = generate_settlement_report(
            db,
            data_refresh_cost_krw=data_refresh_cost_krw,
            ops_cost_krw=ops_cost_krw,
        )
        data = rep.model_dump(mode="json")
        data["csv"] = export_settlement_csv(rep)
        return data

    @app.get("/api/v1/benchmark/framing-bias")
    def api_framing_bias() -> dict[str, Any]:
        return run_framing_bias_benchmark().model_dump(mode="json")

    @app.get("/api/v1/benchmark/multi-model")
    def api_multi_model_bias() -> dict[str, Any]:
        rep = run_multi_model_bias_suite()
        data = rep.model_dump(mode="json")
        data["markdown"] = render_multi_model_markdown(rep)
        return data

    @app.get("/api/v1/benchmark/perf")
    def api_perf_benchmark() -> dict[str, Any]:
        return run_performance_benchmark(iterations=500).model_dump(mode="json")

    @app.get("/api/v1/evalops/hallucination")
    def api_evalops_hallucination() -> dict[str, Any]:
        rep = run_hallucination_evalops_suite()
        data = rep.model_dump(mode="json")
        data["markdown"] = render_evalops_markdown(rep)
        return data

    @app.post("/api/v1/products/match")
    def api_match_products(body: ProductMatchBody) -> dict[str, Any]:
        clusters = cluster_cross_market_items(body.candidates)
        return {"clusters": [c.model_dump(mode="json") for c in clusters]}

    @app.get("/api/v1/verify-all")
    def api_verify_all() -> dict[str, Any]:
        return run_all_compliance_scenarios().model_dump(mode="json")

    @app.post("/api/v1/feeds/ingest-csv")
    def api_ingest_feed(body: FeedIngestBody) -> dict[str, Any]:
        return ingest_merchant_csv_feed(
            body.csv_text,
            seller_id=body.seller_id,
            seller_name=body.seller_name,
            cart_verified_prices_krw=body.cart_verified_prices_krw or None,
        ).model_dump(mode="json")

    @app.post("/api/v1/card-benefits/parse-pdf")
    def api_parse_card_pdf(body: PdfParseBody) -> list[dict[str, Any]]:
        try:
            raw_pdf = base64.b64decode(body.pdf_base64, validate=True)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="올바른 Base64 PDF 데이터가 아닙니다.") from exc
        return [item.model_dump(mode="json") for item in extract_card_rules_from_pdf(raw_pdf)]

    @app.post("/api/v1/pii/redact")
    def api_redact_pii(body: PiiRedactBody) -> dict[str, Any]:
        redacted, kinds = redact_sensitive_text(body.text)
        return {"redacted_text": redacted, "detected_types": kinds}

    @app.post("/api/v1/alerts")
    def api_create_alert(
        body: PriceAlertBody,
        authorization: str | None = Header(default=None),
        x_api_key: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _enforce_trade_auth(body.buyer_id, authorization, x_api_key, scope="trade")
        try:
            rule = watcher.create_alert(**body.model_dump())
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"alert_id": rule.alert_id, "status": rule.status, "target_krw": rule.target_krw}

    @app.post("/api/v1/observations")
    def api_record_observation(body: PriceObservationBody) -> dict[str, Any]:
        triggered = watcher.record_observation(**body.model_dump())
        return {"triggered_alerts": [t.model_dump(mode="json") for t in triggered]}

    @app.get("/api/v1/price-history/{product_key}")
    def api_price_history(product_key: str) -> dict[str, Any]:
        return watcher.get_history(product_key).model_dump(mode="json")

    @app.post("/api/v1/parse-request")
    def api_parse_request(body: ParseRequestBody) -> dict[str, Any]:
        return parse_purchase_request(body.text, now=body.now).model_dump(mode="json")

    @app.post("/api/v1/normalize-spec")
    def api_normalize_spec(body: SpecNormalizeBody) -> dict[str, Any]:
        return normalize_product_spec(body.title, requested_quantity=body.requested_quantity).model_dump(mode="json")

    @app.post("/api/v1/compare")
    def api_compare(body: CompareBody) -> dict[str, Any]:
        return comparator.evaluate(body.candidates, body.constraints).model_dump(mode="json")

    @app.post("/api/v1/payment-paths/optimize")
    def api_optimize_payment(body: PaymentOptimizeBody) -> dict[str, Any]:
        return optimize_payment_paths(
            item_subtotal_krw=body.item_subtotal_krw,
            shipping_krw=body.shipping_krw,
            payment_methods=body.payment_methods,
            coupons=body.coupons,
            points=body.points,
            budget_krw=body.budget_krw,
            point_policy=body.point_policy,
        ).model_dump(mode="json")

    @app.post("/api/v1/card-benefits/evaluate")
    def api_card_benefits(body: CardBenefitBody) -> list[dict[str, Any]]:
        results = [
            evaluate_card_benefit(
                rule,
                body.user,
                merchant=body.merchant,
                cart_payable_krw=body.cart_payable_krw,
            ).model_dump(mode="json")
            for rule in builtin_korean_card_rules()
        ]
        return results

    @app.post("/api/v1/customs/estimate")
    def api_customs_estimate(body: CustomsEstimateBody) -> dict[str, Any]:
        return estimate_korean_import_tax(
            goods_and_local_usd=body.goods_and_local_usd,
            intl_shipping_usd=body.intl_shipping_usd,
            usd_to_krw=body.usd_to_krw,
            dispatch_country=body.dispatch_country,
            category=body.category,
            fta_origin_verified=body.fta_origin_verified,
        ).model_dump(mode="json")

    @app.post("/api/v1/cross-border/routes")
    def api_cross_border_routes(body: CrossBorderRoutesBody) -> list[dict[str, Any]]:
        cands = compare_cross_border_routes(
            product_key=body.product_key,
            title=body.title,
            seller=body.seller,
            product_url=body.product_url,
            item_price_usd=body.item_price_usd,
            weight_kg=body.weight_kg,
            usd_to_krw=body.usd_to_krw,
            category=body.category,
            direct_shipping_usd=body.direct_shipping_usd,
            direct_transit_days=body.direct_transit_days,
            rejected_forwarder_ids=set(body.rejected_forwarder_ids),
        )
        return [c.model_dump(mode="json") for c in cands]

    @app.post("/api/v1/consolidation/compare")
    def api_consolidation(body: ConsolidationBody) -> dict[str, Any]:
        return compare_consolidation(
            body.parcels,
            forwarder_id=body.forwarder_id,
            usd_to_krw=body.usd_to_krw,
        ).model_dump(mode="json")

    @app.post("/api/v1/overseas-payments/compare")
    def api_overseas_payments(body: OverseasPaymentBody) -> list[dict[str, Any]]:
        items = compare_overseas_payment_paths(
            foreign_amount=body.foreign_amount,
            foreign_currency=body.foreign_currency,
            fiat_krw_per_unit=body.fiat_krw_per_unit,
            card_fx_markup_bps=body.card_fx_markup_bps,
            stablecoin_symbol=body.stablecoin_symbol,
            stablecoin_krw_per_unit=body.stablecoin_krw_per_unit,
            held_stablecoin_balance=body.held_stablecoin_balance,
            topup_fee_bps=body.topup_fee_bps,
            network_name=body.network_name,
            network_gas_krw=body.network_gas_krw,
        )
        return [i.model_dump(mode="json") for i in items]

    @app.post("/api/v1/unipass/parse-xml")
    def api_parse_unipass(body: UnipassXmlBody) -> dict[str, Any]:
        return parse_unipass_cargo_xml(body.xml_text).model_dump(mode="json")

    @app.post("/api/v1/flow/search")
    def api_flow_search(body: FlowSearchBody) -> dict[str, Any]:
        return flow.search_offers(
            body.query,
            market=body.market,
            limit=body.limit,
            use_live_search=body.use_live_search,
        ).model_dump(mode="json")

    @app.post("/api/v1/flow/quote")
    def api_flow_quote(body: FlowQuoteBody) -> dict[str, Any]:
        try:
            return flow.build_quote(**body.model_dump()).model_dump(mode="json")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/v1/debug/pg-trace")
    def api_pg_debug_trace(order_id: str | None = Query(default=None)) -> dict[str, Any]:
        return {
            "provider": pg.provider_name,
            "charge_call_count": pg.charge_call_count,
            "events": pg.get_debug_trace(order_id=order_id),
        }

    @app.post("/api/v1/debug/onchain/advance-blocks")
    def api_debug_advance_blocks(body: AdvanceBlocksBody) -> dict[str, Any]:
        return flow.advance_chain_blocks(body.chain, blocks=body.blocks)

    @app.get("/api/v1/debug/onchain/receipts")
    def api_debug_onchain_receipts(
        order_id: str | None = Query(default=None),
        tx_hash: str | None = Query(default=None),
    ) -> dict[str, Any]:
        return {
            "block_numbers": dict(pg.block_numbers),
            "receipts": flow.get_onchain_receipts(order_id=order_id, tx_hash=tx_hash),
        }

    @app.get("/api/v1/orders")
    def api_list_orders(
        buyer_id: str = Query(...),
        status: str | None = Query(default=None),
        limit: int = Query(default=50, ge=1, le=200),
        authorization: str | None = Header(default=None),
        x_api_key: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _enforce_trade_auth(buyer_id, authorization, x_api_key, scope="read")
        items = engine.list_orders(buyer_id, status=status, limit=limit)
        return {"buyer_id": buyer_id, "orders": [item.model_dump(mode="json") for item in items]}

    @app.post("/api/v1/orders")
    def api_create_order(
        body: CreateOrderBody,
        authorization: str | None = Header(default=None),
        x_api_key: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _enforce_trade_auth(body.buyer_id, authorization, x_api_key, scope="trade")
        order = engine.create_order(**body.model_dump())
        return {
            "order_id": order.order_id,
            "buyer_id": order.buyer_id,
            "status": order.status,
            "total_krw": order.total_krw,
            "currency": order.currency,
        }

    @app.post("/api/v1/orders/{order_id}/approvals")
    def api_issue_approval(
        order_id: str,
        body: IssueApprovalBody,
        authorization: str | None = Header(default=None),
        x_api_key: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _enforce_trade_auth(body.buyer_id, authorization, x_api_key, scope="trade")
        try:
            issued = engine.issue_one_time_approval(
                buyer_id=body.buyer_id,
                order_id=order_id,
                max_krw_limit=body.max_krw_limit,
                max_points_limit=body.max_points_limit,
                ttl_seconds=body.ttl_seconds,
            )
            return issued.model_dump(mode="json")
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/v1/orders/{order_id}/execute")
    def api_execute_payment(
        order_id: str,
        body: ExecutePaymentBody,
        authorization: str | None = Header(default=None),
        x_api_key: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _enforce_trade_auth(body.buyer_id, authorization, x_api_key, scope="trade")
        prev_behavior = pg.next_behavior
        prev_chain = pg.next_chain
        pg.next_behavior = body.pg_behavior
        if body.stablecoin_chain is not None:
            pg.next_chain = body.stablecoin_chain
        try:
            outcome = engine.execute_approved_payment(
                buyer_id=body.buyer_id,
                order_id=order_id,
                raw_token=body.raw_token,
                live_quote=body.live_quote,
                pg=pg,
                simulate_post_payment_order_failure=body.simulate_post_payment_order_failure,
            )
            return outcome.model_dump(mode="json")
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        finally:
            pg.next_behavior = prev_behavior
            pg.next_chain = prev_chain

    @app.post("/api/v1/orders/{order_id}/cancel")
    def api_cancel_order(
        order_id: str,
        body: CancelOrderBody,
        authorization: str | None = Header(default=None),
        x_api_key: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _enforce_trade_auth(body.buyer_id, authorization, x_api_key, scope="trade")
        try:
            order = engine.cancel_order(buyer_id=body.buyer_id, order_id=order_id, reason=body.reason)
            return {"order_id": order.order_id, "status": order.status, "reason": body.reason}
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/v1/orders/{order_id}/complete-auth")
    def api_complete_auth(
        order_id: str,
        body: CompleteAuthBody,
        authorization: str | None = Header(default=None),
        x_api_key: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _enforce_trade_auth(body.buyer_id, authorization, x_api_key, scope="trade")
        try:
            res = flow.complete_additional_auth(
                buyer_id=body.buyer_id,
                order_id=order_id,
                attempt_id=body.attempt_id,
                approve=body.approve,
            )
            return res.outcome.model_dump(mode="json")
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/v1/orders/{order_id}/detail")
    def api_get_order_detail(
        order_id: str,
        buyer_id: str = Query(...),
        authorization: str | None = Header(default=None),
        x_api_key: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _enforce_trade_auth(buyer_id, authorization, x_api_key, scope="read")
        try:
            return flow.get_debug_snapshot(buyer_id, order_id)
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc

    @app.get("/api/v1/orders/{order_id}")
    def api_get_order(
        order_id: str,
        buyer_id: str = Query(...),
        authorization: str | None = Header(default=None),
        x_api_key: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _enforce_trade_auth(buyer_id, authorization, x_api_key, scope="read")
        try:
            order = engine.get_order(buyer_id, order_id)
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        logs = engine.get_audit_logs(buyer_id, order_id)
        return {
            "order_id": order.order_id,
            "buyer_id": order.buyer_id,
            "status": order.status,
            "total_krw": order.total_krw,
            "currency": order.currency,
            "audit_logs": [
                {"action": log.action, "summary": log.summary, "created_at": log.created_at.isoformat()}
                for log in logs
            ],
        }

    @app.delete("/api/v1/approvals/{approval_id}")
    def api_revoke_approval(
        approval_id: str,
        buyer_id: str = Query(...),
        authorization: str | None = Header(default=None),
        x_api_key: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _enforce_trade_auth(buyer_id, authorization, x_api_key, scope="trade")
        revoked = engine.revoke_approval(buyer_id=buyer_id, approval_id=approval_id)
        return {"approval_id": approval_id, "buyer_id": buyer_id, "revoked": revoked}

    @app.post("/api/v1/orders/{order_id}/reconcile")
    def api_reconcile(
        order_id: str,
        body: ReconcileBody,
        authorization: str | None = Header(default=None),
        x_api_key: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _enforce_trade_auth(body.buyer_id, authorization, x_api_key, scope="trade")
        try:
            res = flow.reconcile_payment(
                buyer_id=body.buyer_id,
                order_id=order_id,
                attempt_id=body.attempt_id,
                advance_blocks=body.advance_blocks,
                chain=body.chain,
            )
            return res.outcome.model_dump(mode="json")
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/v1/orders/{order_id}/refund")
    def api_refund(
        order_id: str,
        body: RefundBody,
        authorization: str | None = Header(default=None),
        x_api_key: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _enforce_trade_auth(body.buyer_id, authorization, x_api_key, scope="trade")
        try:
            rf = flow.refund_order(
                buyer_id=body.buyer_id,
                order_id=order_id,
                amount_minor=body.amount_minor,
                reason=body.reason,
                pg_refund_behavior=body.pg_refund_behavior,
                idempotency_key=body.idempotency_key,
            )
            return {
                "refund_id": rf.refund_id,
                "order_id": rf.order_id,
                "amount_minor": rf.amount_minor,
                "is_partial": rf.is_partial,
                "status": rf.status,
                "remaining_refundable_minor": rf.order_detail.remaining_refundable_minor,
            }
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/v1/webhooks/{provider}")
    async def api_webhook(
        provider: str,
        request: Request,
        x_fcc_signature: str | None = Header(default=None),
        x_fcc_timestamp: str | None = Header(default=None),
    ) -> dict[str, Any]:
        raw_bytes = await request.body()
        if webhook_secret is not None:
            if not x_fcc_signature or not x_fcc_timestamp or not x_fcc_timestamp.isdigit():
                raise HTTPException(status_code=401, detail="웹훅 서명 헤더(X-FCC-Signature/Timestamp)가 필요합니다.")
            ok, reason = verify_webhook_signature(
                secret=webhook_secret,
                timestamp=int(x_fcc_timestamp),
                signature=x_fcc_signature,
                raw_body=raw_bytes,
            )
            if not ok:
                raise HTTPException(status_code=401, detail=reason)
        body = WebhookBody.model_validate_json(raw_bytes)
        try:
            res = engine.process_payment_webhook(
                provider=provider,
                event_id=body.event_id,
                order_id=body.order_id,
                tx_id=body.tx_id,
                event_type=body.event_type,
                payload=body.payload,
            )
            return res.model_dump(mode="json")
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/v1/recurring")
    def api_create_recurring(
        body: CreateRecurringBody,
        authorization: str | None = Header(default=None),
        x_api_key: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _enforce_trade_auth(body.buyer_id, authorization, x_api_key, scope="trade")
        plan = engine.create_recurring_plan(**body.model_dump())
        return {
            "plan_id": plan.plan_id,
            "status": plan.status,
            "approval_version": plan.approval_version,
            "next_cycle_number": plan.next_cycle_number,
        }

    @app.post("/api/v1/recurring/{plan_id}/hold-once")
    def api_hold_recurring(
        plan_id: str,
        body: RecurringActionBody,
        authorization: str | None = Header(default=None),
        x_api_key: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _enforce_trade_auth(body.buyer_id, authorization, x_api_key, scope="trade")
        try:
            plan = engine.hold_current_recurring_cycle(buyer_id=body.buyer_id, plan_id=plan_id)
            return {"plan_id": plan.plan_id, "one_off_hold_cycle": plan.one_off_hold_cycle}
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc

    @app.post("/api/v1/recurring/{plan_id}/cancel")
    def api_cancel_recurring(
        plan_id: str,
        body: RecurringActionBody,
        authorization: str | None = Header(default=None),
        x_api_key: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _enforce_trade_auth(body.buyer_id, authorization, x_api_key, scope="trade")
        cancelled = engine.cancel_recurring_plan(
            buyer_id=body.buyer_id,
            plan_id=plan_id,
            expected_version=body.expected_version,
        )
        return {"plan_id": plan_id, "cancelled": cancelled}

    scheduler = DurableCommerceScheduler(db)

    @app.post("/api/v1/pii/analyze")
    def api_analyze_pii(body: PiiAnalyzeBody) -> dict[str, Any]:
        return analyze_pii_entities(body.text, strict_luhn=body.strict_luhn).model_dump(mode="json")

    @app.post("/api/v1/onchain/verify")
    def api_verify_onchain(body: OnchainVerifyBody) -> dict[str, Any]:
        try:
            res = verify_onchain_receipt(
                body.receipt,
                chain=body.chain,
                token_symbol=body.token_symbol,
                expected_recipient=body.expected_recipient,
                expected_amount_raw=body.expected_amount_raw,
                latest_block_number=body.latest_block_number,
                expected_sender=body.expected_sender,
                min_confirmations=body.min_confirmations,
            )
            return res.model_dump(mode="json")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/v1/browser/extract-html")
    def api_extract_html(body: HtmlExtractBody) -> dict[str, Any]:
        snap = extract_structured_offer_from_html(
            body.html,
            page_url=body.page_url,
            market=body.market,
            seller=body.seller,
        )
        return snap.model_dump(mode="json")

    @app.post("/api/v1/voice/normalize")
    def api_normalize_voice(body: VoiceNormalizeBody) -> dict[str, Any]:
        return normalize_korean_voice_transcript(body.raw_text).model_dump(mode="json")

    @app.post("/api/v1/kms/rotation-demo")
    def api_kms_rotation_demo() -> dict[str, Any]:
        return run_kms_rotation_demo().model_dump(mode="json")

    @app.post("/api/v1/scheduler/jobs")
    def api_enqueue_job(
        body: ScheduleJobBody,
        authorization: str | None = Header(default=None),
        x_api_key: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _enforce_trade_auth(body.buyer_id, authorization, x_api_key, scope="trade")
        job = scheduler.enqueue_job(
            job_type=body.job_type,
            buyer_id=body.buyer_id,
            target_ref=body.target_ref,
            run_at=body.run_at,
            payload=body.payload,
            max_attempts=body.max_attempts,
        )
        return {"job_id": job.job_id, "job_type": job.job_type, "status": job.status}

    @app.post("/api/v1/scheduler/run-tick")
    def api_scheduler_tick(
        authorization: str | None = Header(default=None),
        x_api_key: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _enforce_trade_auth(None, authorization, x_api_key, scope="trade")
        return scheduler.run_due_jobs(pg=pg).model_dump(mode="json")

    @app.post("/api/v1/bundle/optimize")
    def api_optimize_bundle(body: BundleOptimizeBody) -> dict[str, Any]:
        try:
            res = optimize_multi_seller_bundle(
                items=body.items,
                sellers=body.sellers,
                offers=body.offers,
                max_arrival_days=body.max_arrival_days,
            )
            return res.model_dump(mode="json")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/v1/search/hybrid")
    def api_hybrid_search(body: HybridSearchBody) -> dict[str, Any]:
        idx = HybridSearchIndex(body.catalog)
        hits = idx.search(body.query, top_k=body.top_k, alpha=body.alpha)
        return {"query": body.query, "hits": [h.model_dump(mode="json") for h in hits]}

    @app.post("/api/v1/multimodal/parse")
    def api_multimodal_parse(body: MultimodalIntakeBody) -> dict[str, Any]:
        return parse_receipt_or_label_text(body.ocr_text, source_hint=body.source_hint).model_dump(mode="json")

    @app.post("/api/v1/tracking/timeline")
    def api_tracking_timeline(body: TrackingTimelineBody) -> dict[str, Any]:
        customs = parse_unipass_cargo_xml(body.unipass_xml) if body.unipass_xml else None
        tl = build_unified_shipment_timeline(
            order_id=body.order_id,
            intl_tracking_no=body.intl_tracking_no,
            intl_carrier=body.intl_carrier,
            intl_events=body.intl_events,
            customs=customs,
            kr_tracking_no=body.kr_tracking_no,
            kr_carrier=body.kr_carrier,
            kr_events=body.kr_events,
        )
        return tl.model_dump(mode="json")

    @app.get("/api/v1/stream/compare")
    async def api_stream_compare(text: str = Query(...), postal_code: str = Query(default="04320")):
        """자연어 파싱 → 국내 배송비 추정 → 기준 카탈로그 점검을 SSE 이벤트로 단계별 스트리밍한다."""
        async def _events():
            parsed = parse_purchase_request(text)
            ev1 = json.dumps(parsed.model_dump(mode="json"), ensure_ascii=False)
            yield f"event: parsed\ndata: {ev1}\n\n"
            eta = estimate_kr_domestic_shipping(postal_code=postal_code)
            ev2 = json.dumps(eta.model_dump(mode="json"), ensure_ascii=False)
            yield f"event: shipping_eta\ndata: {ev2}\n\n"
            yield f"event: done\ndata: {json.dumps({'status': 'completed'})}\n\n"

        return StreamingResponse(_events(), media_type="text/event-stream")

    return app


def create_app_from_env() -> FastAPI:
    """운영 컨테이너/uvicorn 실행 시 환경변수에서 영구 DB·보안·속도제한 설정을 자동 로드한다."""
    cfg = RuntimeServerConfig.from_env()
    return create_app(
        db_url=cfg.db_url,
        webhook_secret=cfg.webhook_secret,
        jwt_secret=cfg.jwt_secret,
        api_key=cfg.api_key,
        cors_origins=cfg.cors_origins,
        rate_limit_per_min=cfg.rate_limit_per_min,
    )


app = create_app_from_env()
