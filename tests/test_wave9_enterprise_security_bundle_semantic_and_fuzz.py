"""Wave 9 테스트: JWT/RateLimit, 서킷브레이커/Prometheus/SSE, 번들 최적화, 시맨틱 검색, OCR, 알림, Stripe, 퍼징."""

from __future__ import annotations

import asyncio
import io
import json
import os
import random
import selectors
import time
from contextlib import redirect_stdout
from decimal import Decimal
from unittest.mock import patch

import http_client
import httpx
import pytest

from fcc_commerce.api_security import RuntimeServerConfig, issue_buyer_jwt, verify_buyer_jwt
from fcc_commerce.api_server import create_app
from fcc_commerce.bundle_optimizer import (
    BundleItemNeed,
    SellerItemOffer,
    SellerShippingProfile,
    optimize_multi_seller_bundle,
    run_bundle_optimizer_demo,
)
from fcc_commerce.carrier_tracking import build_unified_shipment_timeline, detect_carrier
from fcc_commerce.circuit_breaker import CircuitBreakerRegistry, CircuitOpenError, CircuitState
from fcc_commerce.cli import main as cli_main
from fcc_commerce.customs_unipass import parse_unipass_cargo_xml
from fcc_commerce.mcp_server import build_mcp_server
from fcc_commerce.models import PointPolicy, from_minor_units, to_minor_units
from fcc_commerce.multimodal_intake import is_valid_ean13, is_valid_upca, parse_receipt_or_label_text
from fcc_commerce.notification_adapters import (
    DiscordWebhookNotifier,
    NotificationDispatcher,
    NotificationMessage,
    SlackWebhookNotifier,
    TelegramBotNotifier,
)
from fcc_commerce.observability import MetricsRegistry, format_structured_log, render_prometheus_metrics
from fcc_commerce.payment_optimizer import (
    Coupon,
    CouponKind,
    PaymentMethodSpec,
    PointAccountState,
    optimize_payment_paths,
)
from fcc_commerce.pg_adapters import PgOutcome, StripePaymentIntentAdapter
from fcc_commerce.pii_guard import is_valid_luhn
from fcc_commerce.semantic_search import HybridSearchIndex, SearchableCatalogItem


class _NoSocketSelector(selectors.BaseSelector):
    def register(self, fileobj, events, data=None):
        return selectors.SelectorKey(fileobj, 0, events, data)

    def unregister(self, fileobj):
        return selectors.SelectorKey(fileobj, 0, 0, None)

    def select(self, timeout=None):
        if timeout and timeout > 0:
            time.sleep(min(timeout, 0.02))
        return []

    def get_map(self):
        return {}


class _SocketlessLoop(asyncio.SelectorEventLoop):
    def __init__(self):
        super().__init__(selector=_NoSocketSelector())

    def _make_self_pipe(self):
        self._ssock = None
        self._csock = None

    def _close_self_pipe(self):
        pass

    def _write_to_self(self, data=b"\0"):
        pass


def _run_async(coro):
    loop = _SocketlessLoop()
    try:
        asyncio.set_event_loop(loop)
        return loop.run_until_complete(coro)
    finally:
        loop.close()
        asyncio.set_event_loop(None)


def _asgi_raw(
    app,
    method: str,
    path: str,
    payload: dict | None = None,
    *,
    query: str = "",
    extra_headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    import anyio.to_thread

    body = json.dumps(payload).encode("utf-8") if payload is not None else b""
    headers = [(b"host", b"testserver")]
    if payload is not None:
        headers.append((b"content-type", b"application/json"))
        headers.append((b"content-length", str(len(body)).encode("ascii")))
    for k, v in (extra_headers or {}).items():
        headers.append((k.lower().encode("ascii"), v.encode("utf-8")))
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method.upper(),
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": query.encode("ascii"),
        "headers": headers,
        "client": ("127.0.0.1", 12345),
        "server": ("testserver", 80),
    }
    sent = False
    status_code = 500
    resp_headers: dict[str, str] = {}
    chunks: list[bytes] = []

    async def receive():
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    async def send(msg):
        nonlocal status_code
        if msg["type"] == "http.response.start":
            status_code = msg["status"]
            for hk, hv in msg.get("headers") or ():
                resp_headers[hk.decode("latin-1").lower()] = hv.decode("latin-1")
        elif msg["type"] == "http.response.body":
            chunks.append(msg.get("body", b""))

    async def _inline(func, *args, **kwargs):
        return func(*args)

    with patch.object(anyio.to_thread, "run_sync", _inline):
        _run_async(app(scope, receive, send))
    return status_code, resp_headers, b"".join(chunks)


def test_jwt_auth_owner_isolation_rate_limit_and_env_config():
    secret = "fcc-super-secret-jwt-key-2026-rfc7518-32b!"
    app = create_app(
        ":memory:",
        jwt_secret=secret,
        api_key="key-admin-123",
        rate_limit_per_min=60.0,
        rate_limit_burst=3.0,
    )
    order_body = {
        "buyer_id": "buyer-A",
        "quote_id": "q1",
        "product_key": "pk1",
        "title": "생수 2L",
        "seller": "국내마트",
        "amount_minor": 15000,
        "total_krw": 15000,
        "payment_route": "card",
    }

    # 1) API 키 누락 -> 401
    st, _, _ = _asgi_raw(app, "POST", "/api/v1/orders", order_body)
    assert st == 401

    # 2) 토큰 발급 후 buyer-A 정상 주문 생성
    st, _, raw = _asgi_raw(
        app,
        "POST",
        "/api/v1/auth/token",
        {"buyer_id": "buyer-A", "scopes": ["read", "trade"]},
        extra_headers={"X-API-Key": "key-admin-123"},
    )
    assert st == 200
    tok_a = json.loads(raw)["access_token"]

    st, _, raw = _asgi_raw(
        app,
        "POST",
        "/api/v1/orders",
        order_body,
        extra_headers={"X-API-Key": "key-admin-123", "Authorization": f"Bearer {tok_a}"},
    )
    assert st == 200 and json.loads(raw)["buyer_id"] == "buyer-A"

    # 3) buyer-A 토큰으로 buyer-B 주문 위조 시도 -> 403
    forged = {**order_body, "buyer_id": "buyer-B"}
    st, _, _ = _asgi_raw(
        app,
        "POST",
        "/api/v1/orders",
        forged,
        extra_headers={"X-API-Key": "key-admin-123", "Authorization": f"Bearer {tok_a}"},
    )
    assert st == 403

    # 4) 같은 엔드포인트 버스트(3회) 소진 후 4번째 호출 -> 429 + Retry-After
    st4, hdr4, _ = _asgi_raw(
        app,
        "POST",
        "/api/v1/orders",
        order_body,
        extra_headers={"X-API-Key": "key-admin-123", "Authorization": f"Bearer {tok_a}"},
    )
    assert st4 == 429 and "retry-after" in hdr4

    # 5) 만료 JWT 직접 검증 차단
    expired = issue_buyer_jwt("buyer-A", secret=secret, ttl_seconds=1, now_ts=1_600_000_000)
    with pytest.raises(PermissionError, match="만료"):
        verify_buyer_jwt(expired, secret=secret)

    # 6) 환경변수 런타임 설정 로더 검증
    with patch.dict(
        os.environ,
        {
            "FCC_DB_URL": "sqlite:///tmp_orders.sqlite3",
            "FCC_JWT_SECRET": secret,
            "FCC_CORS_ORIGINS": "http://localhost:8501,https://fcc.example",
            "FCC_RATE_LIMIT_PER_MIN": "90",
        },
        clear=False,
    ):
        cfg = RuntimeServerConfig.from_env()
        assert cfg.db_url == "sqlite:///tmp_orders.sqlite3"
        assert cfg.jwt_secret == secret
        assert cfg.cors_origins == ["http://localhost:8501", "https://fcc.example"]
        assert cfg.rate_limit_per_min == 90.0


def test_circuit_breaker_http_client_prometheus_and_sse_stream():
    cb = CircuitBreakerRegistry(failure_threshold=2, recovery_timeout_sec=5.0)
    assert cb.record_failure("flaky.shop", now=10.0) == CircuitState.CLOSED
    assert cb.record_failure("flaky.shop", now=11.0) == CircuitState.OPEN

    with pytest.raises(CircuitOpenError):
        cb.allow_request("flaky.shop", now=12.0)

    # 복구 시간 경과 후 HALF_OPEN 프로브 허용 -> 성공 시 CLOSED 복귀
    cb.allow_request("flaky.shop", now=17.0)
    assert cb.snapshots(now=17.0)[0].state == CircuitState.HALF_OPEN
    cb.record_success("flaky.shop")
    assert cb.snapshots(now=18.0)[0].state == CircuitState.CLOSED

    # ResilientHttpClient + 서킷 브레이커 연동 확인
    local_cb = CircuitBreakerRegistry(failure_threshold=1, recovery_timeout_sec=60.0)
    transport = httpx.MockTransport(lambda _r: httpx.Response(503, json={"err": "down"}))
    client = http_client.ResilientHttpClient(transport=transport, circuit_breakers=local_cb)
    with pytest.raises((httpx.HTTPStatusError, CircuitOpenError)):
        client.request_json("https://down.shop.test/api")
    with pytest.raises(CircuitOpenError):
        client.request_json("https://down.shop.test/api")
    client.close()

    # Prometheus 텍스트 포맷 및 PII 마스킹 구조화 JSON 로그
    reg = MetricsRegistry()
    reg.record("GET /health", 2.5)
    prom_text = render_prometheus_metrics(reg, local_cb)
    assert 'fcc_operation_calls_total{operation="GET /health"} 1' in prom_text
    assert 'fcc_circuit_breaker_state{target="down.shop.test"} 2' in prom_text

    log_line = format_structured_log(
        level="info",
        event="order_trace",
        details={"pccc": "P260123456789", "note": "카드 4111-1111-1111-1111"},
    )
    assert "P260123456789" not in log_line and "4111-1111-1111-1111" not in log_line

    # FastAPI /metrics 및 SSE /api/v1/stream/compare 검증
    app = create_app(":memory:")
    st_m, hdr_m, raw_m = _asgi_raw(app, "GET", "/metrics")
    assert st_m == 200 and "text/plain" in hdr_m["content-type"]
    assert b"fcc_operation_calls_total" in raw_m

    st_s, hdr_s, raw_s = _asgi_raw(
        app,
        "GET",
        "/api/v1/stream/compare",
        query="text=%EC%83%9D%EC%88%98%202%EB%AC%B6%EC%9D%8C&postal_code=63000",
    )
    assert st_s == 200 and "text/event-stream" in hdr_s["content-type"]
    sse_text = raw_s.decode("utf-8")
    assert "event: parsed" in sse_text and "event: shipping_eta" in sse_text and "event: done" in sse_text


def test_bundle_optimizer_free_shipping_coupon_and_overseas_duty_split():
    demo = run_bundle_optimizer_demo()
    assert demo.total_krw <= (demo.naive_per_item_cheapest_krw or 10**12)
    assert demo.total_krw <= (demo.cheapest_single_seller_krw or 10**12)
    assert demo.savings_vs_naive_krw > 0

    # 해외 직구 2품목 합계 260,000원(>210,000원 면세 한도)일 때 두 해외 상점으로 분할하면 관부가세를 회피한다!
    split = optimize_multi_seller_bundle(
        items=[
            BundleItemNeed(item_id="a", title="독일 만년필 A", quantity=1),
            BundleItemNeed(item_id="b", title="독일 잉크세트 B", quantity=1),
        ],
        sellers=[
            SellerShippingProfile(
                seller_id="eu1",
                seller_name="유럽샵 1",
                market="DE",
                base_shipping_krw=10000,
                overseas_de_minimis_krw=210000,
            ),
            SellerShippingProfile(
                seller_id="eu2",
                seller_name="유럽샵 2",
                market="FR",
                base_shipping_krw=10000,
                overseas_de_minimis_krw=210000,
            ),
        ],
        offers=[
            SellerItemOffer(item_id="a", seller_id="eu1", unit_price_krw=130000),
            SellerItemOffer(item_id="a", seller_id="eu2", unit_price_krw=135000),
            SellerItemOffer(item_id="b", seller_id="eu1", unit_price_krw=130000),
            SellerItemOffer(item_id="b", seller_id="eu2", unit_price_krw=132000),
        ],
    )
    assert len(split.allocations) == 2
    assert all(a.estimated_customs_tax_krw == 0 for a in split.allocations)
    assert split.savings_vs_single_seller_krw > 20_000


def test_hybrid_semantic_search_and_multimodal_ocr_barcode_intake():
    catalog = [
        SearchableCatalogItem(
            item_id="xm5",
            title="Sony WH-1000XM5 Bluetooth ANC Headset",
            seller="US Audio",
            market="US",
            total_krw=395000,
        ),
        SearchableCatalogItem(
            item_id="lamy",
            title="LAMY Safari Fountain Pen Black",
            seller="DE Pen",
            market="DE",
            total_krw=32000,
        ),
        SearchableCatalogItem(
            item_id="water",
            title="삼다수 생수 2L x 6병",
            seller="국내마트",
            market="KR",
            total_krw=8500,
        ),
    ]
    idx = HybridSearchIndex(catalog)
    hits_anc = idx.search("노캔 무선 헤드폰", top_k=3)
    assert hits_anc and hits_anc[0].item_id == "xm5"
    assert "anc" in hits_anc[0].matched_concepts

    hits_pen = idx.search("입문 만년필", top_k=3)
    assert hits_pen and hits_pen[0].item_id == "lamy"

    # 바코드 체크디짓 + 영수증 OCR 파싱
    assert is_valid_ean13("4548736132566") is True
    assert is_valid_ean13("4548736132560") is False
    assert is_valid_upca("036000291452") is True
    assert is_valid_upca("036000291459") is False

    ocr = "영수증\n소니 WH-1000XM5 무선 헤드폰 256GB\nEAN 4548736132566\n결제금액 ₩389,000"
    parsed = parse_receipt_or_label_text(ocr)
    assert parsed.validated_gtin == "4548736132566"
    assert "WH-1000XM5" in parsed.model_codes
    assert parsed.detected_price_amount == Decimal("389000")
    assert parsed.detected_currency == "KRW"


def test_notification_adapters_redact_pii_and_isolate_failures():
    captured_payloads: list[dict] = []

    def ok_handler(request: httpx.Request) -> httpx.Response:
        captured_payloads.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json={"ok": True})

    def fail_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, text="bad webhook")

    dispatcher = NotificationDispatcher(
        [
            SlackWebhookNotifier("https://hooks.slack.test/abc", transport=httpx.MockTransport(ok_handler)),
            TelegramBotNotifier("123:tok", "999", transport=httpx.MockTransport(ok_handler)),
            DiscordWebhookNotifier("https://discord.test/wh", transport=httpx.MockTransport(fail_handler)),
        ]
    )
    msg = NotificationMessage(
        category="customs_reminder",
        title="통관 보완 안내 P260123456789",
        body="결제 카드 4111-1111-1111-1111 영수증을 제출하세요.",
    )
    results = dispatcher.dispatch(msg)
    assert len(results) == 3
    assert results[0].delivered is True and results[1].delivered is True and results[2].delivered is False
    assert set(results[0].redacted_pii_types) >= {"PCCC", "CARD_NUMBER"}
    for sent in captured_payloads:
        dumped = json.dumps(sent, ensure_ascii=False)
        assert "P260123456789" not in dumped
        assert "4111-1111-1111-1111" not in dumped


def test_stripe_adapter_and_unified_carrier_tracking_timeline():
    def stripe_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/payment_intents" and request.method == "POST":
            return httpx.Response(200, json={"id": "pi_test_123", "status": "succeeded", "amount": 5000})
        if request.url.path == "/v1/payment_intents/pi_test_123" and request.method == "GET":
            return httpx.Response(
                200,
                json={"id": "pi_test_123", "status": "succeeded", "amount": 5000, "currency": "usd"},
            )
        if request.url.path == "/v1/refunds":
            return httpx.Response(200, json={"id": "re_test_1", "status": "succeeded"})
        return httpx.Response(404, json={"error": {"message": "not found"}})

    stripe = StripePaymentIntentAdapter(secret_key="sk_test_mock", transport=httpx.MockTransport(stripe_handler))
    ch = stripe.charge(
        attempt_id="att_1",
        idempotency_key="idem:ord1:v1",
        amount_minor=5000,
        currency="USD",
        payment_method="pm_card_visa",
        order_id="ord1",
    )
    assert ch.outcome == PgOutcome.APPROVED and ch.tx_id == "pi_test_123"
    q = stripe.query_transaction(idempotency_key="idem:ord1:v1", tx_id="pi_test_123")
    assert q.outcome == PgOutcome.APPROVED
    rf = stripe.refund(tx_id="pi_test_123", amount_minor=2000, currency="USD", reason="partial")
    assert rf.succeeded is True and rf.refunded_minor == 2000

    assert detect_carrier("1Z999AA10123456784") == "UPS"
    assert detect_carrier("EG123456789KR") == "EMS_KRPOST"
    assert detect_carrier("1234567890") == "DHL"

    xml = (
        "<cargCsclPrgsInfoQryRtnVo><tCnt>1</tCnt>"
        "<cargCsclPrgsInfoQryVo><cargMtNo>26KCS00001</cargMtNo>"
        "<prgsStts>통관보류</prgsStts><csclPrgsStts>서류보완요구</csclPrgsStts></cargCsclPrgsInfoQryVo>"
        "<cargCsclPrgsInfoDtlQryVo><cargTrcnRelaBsopTpcd>통관보류</cargTrcnRelaBsopTpcd>"
        "<rlbrCn>결제영수증 제출</rlbrCn></cargCsclPrgsInfoDtlQryVo></cargCsclPrgsInfoQryRtnVo>"
    )
    tl = build_unified_shipment_timeline(
        order_id="ord-cb-9",
        intl_tracking_no="1234567890",
        intl_events=[{"status": "독일 프랑크푸르트 출고", "location": "FRA"}],
        customs=parse_unipass_cargo_xml(xml),
    )
    assert tl.intl_carrier == "DHL"
    assert tl.current_stage == "customs_action_required"
    assert tl.needs_buyer_action is True


def test_property_based_fuzzing_money_luhn_payment_and_bundle_invariants():
    """결정론적 시드 기반 300+ 무작위 케이스 속성 검증 (화폐 정수·Luhn·결제 한도·번들 전역 최적성)."""
    rng = random.Random(20261211)

    # 1) 화폐 최소 단위 왕복 불변식 (100건)
    for _ in range(100):
        cur = rng.choice(["KRW", "JPY", "USD", "EUR"])
        minor = rng.randint(0, 10_000_000)
        dec = from_minor_units(minor, cur)
        assert to_minor_units(dec, cur) == minor

    # 2) Luhn 카드 생성·단일 자리 변조 불변식 (100건)
    for _ in range(100):
        body = [rng.randint(0, 9) for _ in range(15)]
        # 체크디짓 계산
        for chk in range(10):
            cand = "".join(str(d) for d in body) + str(chk)
            if is_valid_luhn(cand):
                # 한 자리 숫자를 바꾸면 반드시 Luhn 실패
                mut_digit = (int(cand[3]) + rng.randint(1, 9)) % 10
                mutated = cand[:3] + str(mut_digit) + cand[4:]
                assert is_valid_luhn(mutated) is False
                break

    # 3) 결제 최적화 예산·포인트 잔액 불변식 (80건)
    for _ in range(80):
        sub = rng.randint(10, 100) * 1000
        ship = rng.choice([0, 2500, 3000])
        budget = rng.randint(20, 110) * 1000
        approved_p = rng.randint(0, 10) * 1000
        actual_p = rng.randint(0, 10) * 1000
        opt = optimize_payment_paths(
            item_subtotal_krw=sub,
            shipping_krw=ship,
            payment_methods=[PaymentMethodSpec(method_id="card", name="카드", future_reward_krw=5000)],
            coupons=[
                Coupon(coupon_id="c1", name="공통", kind=CouponKind.UNIVERSAL, flat_discount_krw=2000),
                Coupon(
                    coupon_id="c2",
                    name="추가",
                    kind=CouponKind.ADDITIONAL,
                    flat_discount_krw=3000,
                    exclusive_with_points=True,
                ),
            ],
            points=PointAccountState(approved_limit_points=approved_p, actual_available_points=actual_p),
            budget_krw=budget,
            point_policy=rng.choice([PointPolicy.PRESERVE, PointPolicy.MINIMIZE_CASH]),
        )
        for path in opt.eligible_paths:
            assert path.cash_now_krw <= budget
            assert path.points_used_krw <= min(approved_p, actual_p)
            assert path.cash_now_krw >= 0

    # 4) 다품목 번들 전역 최적성 불변식 (50건)
    for _ in range(50):
        n_items = rng.randint(2, 4)
        items = [BundleItemNeed(item_id=f"i{k}", title=f"품목{k}", quantity=rng.randint(1, 2)) for k in range(n_items)]
        sellers = [
            SellerShippingProfile(
                seller_id=f"s{j}",
                seller_name=f"판매처{j}",
                market="KR" if j < 2 else "US",
                base_shipping_krw=rng.choice([0, 3000, 8000]),
                free_shipping_threshold_krw=rng.choice([None, 30000, 50000]),
                cart_coupon_min_spend_krw=40000,
                cart_coupon_discount_krw=rng.choice([0, 2000, 5000]),
            )
            for j in range(3)
        ]
        offers = [
            SellerItemOffer(
                item_id=it.item_id,
                seller_id=s.seller_id,
                unit_price_krw=rng.randint(5, 45) * 1000,
            )
            for it in items
            for s in sellers
        ]
        res = optimize_multi_seller_bundle(items=items, sellers=sellers, offers=offers)
        assert res.total_krw <= (res.naive_per_item_cheapest_krw or 10**12)
        assert res.total_krw <= (res.cheapest_single_seller_krw or 10**12)


def test_wave9_api_mcp_and_cli_endpoints():
    app = create_app(":memory:")
    st, _, raw = _asgi_raw(app, "GET", "/api/v1/circuit-breakers")
    assert st == 200 and "breakers" in json.loads(raw)

    st, _, raw = _asgi_raw(
        app,
        "POST",
        "/api/v1/multimodal/parse",
        {"ocr_text": "Sony WH-1000XM5\n4548736132566\n$299.99"},
    )
    assert st == 200 and json.loads(raw)["validated_gtin"] == "4548736132566"

    ro_mcp = build_mcp_server(enable_execution_tools=False)
    tools = {t.name for t in _run_async(ro_mcp.list_tools())}
    assert {
        "optimize_multi_item_bundle_demo",
        "hybrid_semantic_product_search",
        "parse_receipt_or_barcode_intake",
        "build_unified_shipment_timeline",
    } <= tools

    for argv, expected in (
        (["bundle-demo"], '"total_krw"'),
        (["metrics"], "fcc_operation_calls_total"),
    ):
        buf = io.StringIO()
        with redirect_stdout(buf):
            assert cli_main(argv) == 0
        assert expected in buf.getvalue()
